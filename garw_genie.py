#!/usr/bin/env python3
"""
GARW Genie
==========
Cross-platform (Windows / macOS / Linux) tool for managing dash screens on a
GARW IC7 cluster over SSH/SFTP.

  * Install from .zip (Device Dashes tab) — validate a zip of one or many dashes and push it to the unit
  * GitHub repos  — track dash repos, see when a new commit lands, install/update
  * Device        — list installed dashes (with the repo/commit they came from),
                    delete dashes, reboot

Every dash lives in /opt/IC7/library/<Name>/ and must contain <Name>.qml and
<Name>.qml.png.  Dashes installed from GitHub also carry a small hidden
.garw_source.json recording the repo, branch and commit, so any laptop running
this tool can tell whether an update is available.

Firmware gate: v5+ firmware lives in /opt/IC7; v4 lived in /opt/Garw_IC7.
The tool refuses to touch a v4 unit (or a unit with both / neither).

Dependencies:  pip install paramiko      (GitHub access uses only the stdlib)
"""

import base64
import http.client
import io
import json
import logging
import logging.handlers
import os
import platform
import queue
import re
import socket
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field

# laptimer.py and the lapanalysis/ folder ship beside this file (they are part of GARW Genie, not pip packages).
# Make sure that folder is importable however the app was started — from an IDE, a launcher or shortcut that runs
# it from another directory, or through a symlink.
_APP_DIR = os.path.dirname(os.path.realpath(os.path.abspath(__file__)))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)
try:
    import laptimer as _lt
except ImportError:  # pragma: no cover
    _lt = None
try:
    import service as _svc
except ImportError:  # pragma: no cover
    _svc = None
try:                     # Lap Analysis: the analysis core needs numpy; the full window also needs PySide6 + pyqtgraph
    import lapanalysis as _la
    _LA_ERROR = ""
except Exception as _e:  # pragma: no cover
    _la = None
    if isinstance(_e, ModuleNotFoundError) and (_e.name or "").split(".")[0] == "lapanalysis":
        # the folder itself is missing — no pip install will fix that
        _LA_ERROR = (f"the 'lapanalysis' folder isn't next to garw_genie.py (looked in {_APP_DIR}). It is part of "
                     "GARW Genie, not a pip package: keep the whole GARW_Genie folder together — garw_genie.py, "
                     "laptimer.py and the lapanalysis folder — rather than copying garw_genie.py on its own.")
    elif "baseline optimizations" in str(_e) or "X86_V2" in str(_e):
        # NumPy 2.4+ needs an x86-64-v2 processor (SSE4.2 / POPCNT); older ones need NumPy 2.3 or earlier
        _LA_ERROR = ("the installed NumPy needs a newer processor than this computer has (NumPy 2.4 and later "
                     "require SSE4.2). Install the last version that runs on it:  pip install \"numpy<2.4\"  "
                     "— newer GARW Genie builds include it.")
    else:
        _LA_ERROR = f"{type(_e).__name__}: {_e}"
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# On Windows, a --windowed (no-console) app that runs a console program such as netsh, ipconfig or
# ccrypt gets a black command window flashing up for every call — and the Wi-Fi monitor calls netsh
# every few seconds. Route every subprocess through CREATE_NO_WINDOW so nothing ever pops up.
if platform.system() == "Windows":
    _CREATE_NO_WINDOW = 0x08000000

    def _hide_console(kwargs: dict) -> dict:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_NO_WINDOW
        if "startupinfo" not in kwargs:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kwargs["startupinfo"] = si
        return kwargs

    _sp_run, _sp_popen = subprocess.run, subprocess.Popen

    def _run_hidden(*a, **k):
        return _sp_run(*a, **_hide_console(k))

    class _PopenHidden(_sp_popen):
        def __init__(self, *a, **k):
            super().__init__(*a, **_hide_console(k))

    subprocess.run, subprocess.Popen = _run_hidden, _PopenHidden

PARAMIKO_ERROR: Optional[str] = None
try:
    import paramiko
except Exception as _e:  # pragma: no cover — not just ImportError: a broken dependency (cryptography, bcrypt,
    paramiko = None      # PyNaCl) raises its own errors, and the message is what tells us which one
    PARAMIKO_ERROR = f"{type(_e).__name__}: {_e}"

APP_NAME = "GARW Genie"
APP_VERSION = "6.5.1"

TARGET_SSID = "GARW"
WIFI_PASSWORD = "garwicxX"      # the unit's own hotspot; editable in the header
HOST = "192.168.42.1"
PORT = 22
USERNAME = "root"
PASSWORD = "root"
LIBRARY_DIR = "/opt/IC7/library"
BINARY_PATH = "/opt/IC7/bin/IC7"
VERSION_FILE = "/opt/IC7/version.txt"        # firmware 5.5+: the version as a plain string, e.g. "5.5"
# v4 firmware lived here. Its presence (with no /opt/IC7) means the unit is too old.
LEGACY_DIR = "/opt/Garw_IC7"
LEGACY_BINARY_PATH = f"{LEGACY_DIR}/bin/Garw_IC7"

# Version gate: v5+ firmware moved from /opt/Garw_IC7 to /opt/IC7, so the
# directory layout is the authoritative check. The float32 version literal in
# the binary is read only for display — its offset shifts between builds
# (57832 documented, 56808 in the reference v5.2 binary; neither is valid in v4).
VERSION_OFFSETS = (57832, 56808)
VERSION_SANE_RANGE = (1.0, 99.0)
MIN_VERSION = 5.0

SCREEN_CONFIGS_DIR = "/opt/IC7/screen_configs"   # per-dash settings files, named inside each .qml
SCREEN_ENABLED_FILE = "/opt/IC7/screen_enabled.txt"   # active screens, one per line (see below)
# Two formats, one per line in slot order, padded with blank lines:
#   * index (older binaries): a 0-based screen index — the model below.
#   * name (newer binaries): the screen's name exactly as it appears in /opt/IC7/library — the dash folder's
#     name, or an encrypted add-on's file name without ".enc" (e.g. "GTDash", "LapTimer"). No built-ins.
# Which one a unit uses is read off its own file: any non-numeric line means names. GARW Genie always writes
# back in the format the unit already uses.
SCREEN_FORMAT_INDEX, SCREEN_FORMAT_NAME = "index", "name"
# Screen index model (v5): 0-4 are the screens built into the GARW binary, in this order. From 5 onwards the
# firmware takes the dash FOLDERS in /opt/IC7/library sorted by name, then the encrypted add-ons (Name.enc)
# sorted by name, appended after the folders. Both sorts are case-INSENSITIVE — QDir's default sort is
# Name | IgnoreCase — so "LapTimer" < "LeMansGT" < "LFA" and "Danver" < "DDUDash" (confirmed on a unit:
# index 10 showed LapTimer with AgeSolo, Danver, DDUDash, GTDash, Kamata ahead of it).
BUILTIN_SCREENS = ("Lotus Elise S2 (05)", "Lotus Elise S2 (08)", "Lotus Elise S3", "Race", "111st")
MAX_ACTIVE_SCREENS = 6


def library_order(entries) -> List[str]:
    """Names in the firmware's screen order: sorted folders, then sorted .enc add-ons.
    entries: dicts with name/enc (from list_dashes) or plain names (treated as folders)."""
    key = str.lower
    folders = sorted((e["name"] if isinstance(e, dict) else e for e in entries if not (isinstance(e, dict) and e.get("enc"))), key=key)
    encs = sorted((e["name"] for e in entries if isinstance(e, dict) and e.get("enc")), key=key)
    return folders + encs


def parse_enabled_screens(text: str) -> Tuple[list, int, str]:
    """Parse screen_enabled.txt → (screens in slot order, line count, format). Numbers → index format;
    any non-numeric line → name format (newer binaries), keeping every non-blank line as a name."""
    lines = text.split("\n")
    vals = [ln.strip() for ln in lines if ln.strip()]
    if any(not v.isdigit() for v in vals):
        return vals, len(lines), SCREEN_FORMAT_NAME
    return [int(v) for v in vals], len(lines), SCREEN_FORMAT_INDEX


def screen_index_table(entries) -> List[Tuple[int, str, bool]]:
    """[(index, label, is_builtin)] — the list screen_enabled.txt indexes into."""
    table = [(i, n, True) for i, n in enumerate(BUILTIN_SCREENS)]
    for j, n in enumerate(library_order(entries)):
        table.append((len(BUILTIN_SCREENS) + j, n, False))
    return table


ASSETS_DIR = "/opt/IC7"                          # branding assets live beside the binary (v5+)
LEGACY_ASSETS_DIR = "/opt/Garw_IC7"              # … and beside the v4 binary on v4 units
DEVICE_ASSETS = (
    # key, title, fixed file name on the unit, kind, limit, what it does, device menu item
    ("bootlogo", "Boot logo", "bootlogo.png", "png", (800, 480),
     "ignition-on welcome image (alternative to the video)", "Startup → Ignition on welcome"),
    ("welcome", "Welcome video", "welcome.mp4", "mp4", 2 * 1024 * 1024,
     "ignition-on welcome video (alternative to the logo)",
     "Startup → Ignition on welcome"),
    ("logo", "Ignition-off screen", "logo.png", "png", (800, 480),
     "shown when the ignition is switched off", "Startup → Ignition off screen"),
)
VIDEO_SIZE = (800, 480)   # the welcome video is scaled to the panel, H.264 only
# Firmware 6.13+ lists the setting that picks each start-up file in GET /settings. Found by its label and
# choice text (the ids aren't fixed here): asset key -> (setting pattern, choice pattern).
ASSET_SETTINGS = {
    "bootlogo": (r"ignition.?on.*welcome|^welcome", r"boot\s*logo|^logo$"),
    "welcome": (r"ignition.?on.*welcome|^welcome", r"video"),
    "logo": (r"ignition.?off", r"logo"),
}


def find_asset_setting(settings: list, key: str) -> Optional[Tuple[dict, dict]]:
    """(setting, choice) in a GET /settings list that switches the start-up file `key` on, or None."""
    pattern = ASSET_SETTINGS.get(key)
    if not pattern:
        return None
    for setting in settings or []:
        if not isinstance(setting, dict) or setting.get("kind") != "choice":
            continue
        name = f"{setting.get('label', '')} {str(setting.get('id', '')).replace('_', ' ')}"
        if not re.search(pattern[0], name.strip(), re.I):
            continue
        for choice in setting.get("choices") or []:
            if re.search(pattern[1], str(choice.get("label", "")).strip(), re.I):
                return setting, choice
    return None


ASSET_ENABLE_HINT = ("Uploading a file doesn't switch it on. On the device, open Main OS settings (hold L or R about "
                     "2 s — the Controller tab's L/R buttons do this) → Startup, then pick it under 'Ignition on welcome' "
                     "(boot logo OR welcome video — the device shows one or the other) or 'Ignition off screen'.")


def png_size(data: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) from a PNG header, or None if it isn't a PNG."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def is_mp4(data: bytes) -> bool:
    """MP4/QuickTime container check: an 'ftyp' box within the first bytes."""
    return len(data) >= 12 and data[4:8] == b"ftyp"


MP4_CODEC_NAMES = {"avc1": "H.264", "avc3": "H.264", "hvc1": "H.265/HEVC", "hev1": "H.265/HEVC",
                   "vp09": "VP9", "vp08": "VP8", "av01": "AV1", "mp4v": "MPEG-4 Part 2", "mjpa": "Motion JPEG"}
VIDEO_CODEC_OK = ("avc1", "avc3")   # what the device's GStreamer can decode (H.264); VP9 etc. give "No decoder available"


def mp4_info(data: bytes) -> dict:
    """Parse an MP4 just enough to know what the device will face: video codec fourcc, width,
    height, duration (s). Pure Python box walk (moov/trak/mdia/minf/stbl/stsd + mvhd)."""
    info: dict = {"codec": None, "width": None, "height": None, "duration": None, "audio": False}

    def boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(data[pos:pos + 4], "big")
            typ = data[pos + 4:pos + 8]
            hdr = 8
            if size == 1:
                size = int.from_bytes(data[pos + 8:pos + 16], "big")
                hdr = 16
            elif size == 0:
                size = end - pos
            if size < hdr:
                return
            yield typ, pos + hdr, min(pos + size, end)
            pos += size

    def walk(start: int, end: int):
        for typ, a, b in boxes(start, end):
            if typ in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
                walk(a, b)
            elif typ == b"mvhd" and info["duration"] is None:
                ver = data[a]
                if ver == 1:
                    ts, dur = int.from_bytes(data[a + 20:a + 24], "big"), int.from_bytes(data[a + 24:a + 32], "big")
                else:
                    ts, dur = int.from_bytes(data[a + 12:a + 16], "big"), int.from_bytes(data[a + 16:a + 20], "big")
                if ts:
                    info["duration"] = dur / ts
            elif typ == b"stsd":
                n = int.from_bytes(data[a + 4:a + 8], "big")
                pos = a + 8
                for _ in range(n):
                    esize = int.from_bytes(data[pos:pos + 4], "big")
                    fourcc = data[pos + 4:pos + 8].decode("latin-1")
                    if fourcc in MP4_CODEC_NAMES or fourcc.startswith(("avc", "hvc", "hev", "vp0", "av0", "mp4v")):
                        if info["codec"] is None:
                            info["codec"] = fourcc
                            info["width"] = int.from_bytes(data[pos + 32:pos + 34], "big")
                            info["height"] = int.from_bytes(data[pos + 34:pos + 36], "big")
                    elif fourcc in ("mp4a", "ac-3", "ec-3", "Opus", "alac", "fLaC"):
                        info["audio"] = True
                    pos += max(esize, 8)
    try:
        walk(0, len(data))
    except Exception:
        pass
    return info


def find_ffmpeg() -> Optional[str]:
    """ffmpeg on PATH, else the one bundled with imageio-ffmpeg (shipped in the standalone app)."""
    import shutil
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def video_still_png(video: "str | bytes") -> Optional[bytes]:
    """One frame of a video (a path, or the file's bytes) as PNG bytes, for a preview. None without ffmpeg
    or when the video can't be read. Takes the frame at 1 s, or the first one for a very short video."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    tmp = None
    try:
        if isinstance(video, (bytes, bytearray)):
            fd, tmp = tempfile.mkstemp(suffix=".mp4")
            with os.fdopen(fd, "wb") as fh:
                fh.write(video)
            video = tmp
        for seconds in ("1", "0"):
            result = subprocess.run([ffmpeg, "-loglevel", "error", "-ss", seconds, "-i", video, "-frames:v", "1",
                                     "-f", "image2pipe", "-c:v", "png", "-"], capture_output=True, timeout=20,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.stdout:
                return result.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return None


def prepare_video(path: str, target: Tuple[int, int], max_bytes: int, out_path: str, fit: str = "letterbox",
                  log=lambda m: None) -> Tuple[str, str]:
    """Re-encode any video ffmpeg can read into what the device plays: H.264 (baseline, yuv420p)
    in an MP4, exactly target size, no audio, under max_bytes. Returns (out_path, description)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not available to convert the video (pip install imageio-ffmpeg, or install ffmpeg).")
    w, h = target
    if fit == "stretch":
        vf = f"scale={w}:{h}"
    elif fit == "crop":
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    else:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black"
    vf += ",fps=30,format=yuv420p"
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    base = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", path, "-vf", vf, "-an",
            "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.1", "-preset", "medium",
            "-movflags", "+faststart", "-f", "mp4"]
    duration = None
    try:
        with open(path, "rb") as fh:
            duration = mp4_info(fh.read()).get("duration")
    except OSError:
        pass
    attempts = [["-crf", "24"]]
    if duration:
        kbps = int(max_bytes * 8 / duration / 1000 * 0.85)   # 15 % headroom for container overhead
        attempts += [["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"],
                     ["-b:v", f"{kbps // 2}k", "-maxrate", f"{kbps // 2}k", "-bufsize", f"{kbps}k"]]
    else:
        attempts += [["-crf", "30"], ["-crf", "36"]]
    last = ""
    for extra in attempts:
        log(f"  ffmpeg → H.264 {w}×{h} ({' '.join(extra)}) …")
        r = subprocess.run(base + extra + [out_path], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg failed: " + (r.stderr.strip().splitlines() or ["unknown error"])[-1])
        size = os.path.getsize(out_path)
        last = f"{size / 1024 / 1024:.2f} MB"
        if size <= max_bytes:
            return out_path, f"re-encoded to H.264 {w}×{h} ({fit}), no audio, {last}"
    raise RuntimeError(f"Could not get the video under {max_bytes / 1024 / 1024:.0f} MB (best attempt {last}) — trim it shorter.")


IMAGE_FIT_MODES = ("Letterbox (keep ratio)", "Fill & crop", "Stretch")


def prepare_image(path: str, target: Tuple[int, int], out_path: str, fit: str = "letterbox") -> Tuple[str, str]:
    """Turn any image Pillow can read into a PNG of exactly `target` size at out_path.
    Returns (out_path, description of what was done). `fit` is how a wrong-shaped image is
    handled: 'letterbox' scales to fit and pads with black (nothing lost, bars possible);
    'crop' scales to fill and trims the overflow (no bars, edges lost); 'stretch' resizes
    to the exact size ignoring the ratio. Transparency is flattened onto black."""
    from PIL import Image
    im = Image.open(path)
    fmt = (im.format or "image").upper()
    src_w, src_h = im.size
    im = im.convert("RGBA")
    steps = []
    if fmt != "PNG":
        steps.append(f"{fmt} → PNG")
    if (src_w, src_h) != tuple(target):
        same_ratio = abs(src_w / src_h - target[0] / target[1]) < 0.005
        if fit == "stretch" or same_ratio:
            im = im.resize(target, Image.LANCZOS)
            how = "" if same_ratio else " (stretched)"
        elif fit == "crop":
            k = max(target[0] / src_w, target[1] / src_h)
            new = (max(1, round(src_w * k)), max(1, round(src_h * k)))
            im = im.resize(new, Image.LANCZOS)
            left, top = (new[0] - target[0]) // 2, (new[1] - target[1]) // 2
            im = im.crop((left, top, left + target[0], top + target[1]))
            how = " (filled, edges cropped)"
        else:
            k = min(target[0] / src_w, target[1] / src_h)
            new = (max(1, round(src_w * k)), max(1, round(src_h * k)))
            im = im.resize(new, Image.LANCZOS)
            canvas = Image.new("RGBA", target, (0, 0, 0, 255))
            canvas.paste(im, ((target[0] - new[0]) // 2, (target[1] - new[1]) // 2), im)
            im = canvas
            how = " (letterboxed on black)"
        steps.append(f"{src_w}×{src_h} → {target[0]}×{target[1]}{how}")
    bg = Image.new("RGB", im.size, (0, 0, 0))
    bg.paste(im, mask=im.split()[3])
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    bg.save(out_path, "PNG", optimize=True)
    return out_path, ", ".join(steps) if steps else "already a {0}×{1} PNG".format(*target)


def check_asset_file(path: str, kind: str, limit, fname: str = "", fit: str = "letterbox") -> Tuple[bool, str, Optional[str]]:
    """Validate (and, for images, auto-convert) a local file for one of DEVICE_ASSETS.
    -> (ok, message, path to upload). For PNG assets any image Pillow can open is accepted:
    it is converted to PNG and fitted to the required size; the path returned is the
    converted file. Without Pillow the file must already be a PNG of the exact size."""
    if not path or not os.path.isfile(path):
        return False, "Select a file.", None
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(64)
    name = os.path.basename(path)
    if kind == "png":
        dims = png_size(head)
        if dims == tuple(limit):
            return True, f"✓ {name}: PNG {dims[0]}×{dims[1]}, {size / 1024:.0f} KB — ready as is", path
        try:
            import PIL  # noqa: F401
        except ImportError:
            if not dims:
                return False, f"✗ {name}: not a PNG (install Pillow — pip install pillow — and the app converts JPEG/other images for you).", None
            return False, f"✗ {name}: {dims[0]}×{dims[1]} px — must be exactly {limit[0]}×{limit[1]} (install Pillow and the app resizes it for you).", None
        try:
            out = str(CONFIG_DIR / "converted" / (fname or "image.png"))
            out, what = prepare_image(path, tuple(limit), out, fit)
        except Exception as e:
            return False, f"✗ {name}: not an image I can read ({e}).", None
        return True, f"✓ {name}: converted — {what} ({os.path.getsize(out) / 1024:.0f} KB). Preview shows the result.", out
    if kind == "mp4":
        info = {}
        if is_mp4(head):
            with open(path, "rb") as fh:
                info = mp4_info(fh.read())
        codec = info.get("codec")
        dims = (info.get("width"), info.get("height"))
        good = (is_mp4(head) and codec in VIDEO_CODEC_OK and dims == tuple(VIDEO_SIZE) and size <= limit)
        desc = (f"{MP4_CODEC_NAMES.get(codec, codec or 'unknown codec')} {dims[0]}×{dims[1]}" if codec else "not an MP4")
        dur = f", {info['duration']:.1f} s" if info.get("duration") else ""
        if good:
            return True, f"✓ {name}: {desc}{dur}, {size / 1024 / 1024:.2f} MB — ready as is", path
        if not find_ffmpeg():
            why = ("not an MP4" if not is_mp4(head) else
                   f"codec is {MP4_CODEC_NAMES.get(codec, codec)} — the device only plays H.264" if codec not in VIDEO_CODEC_OK else
                   f"{dims[0]}×{dims[1]} — must be {VIDEO_SIZE[0]}×{VIDEO_SIZE[1]}" if dims != tuple(VIDEO_SIZE) else
                   f"{size / 1024 / 1024:.2f} MB — must be under {limit / 1024 / 1024:.0f} MB")
            return False, f"✗ {name}: {why}. ffmpeg isn't available to convert it (pip install imageio-ffmpeg).", None
        try:
            out = str(CONFIG_DIR / "converted" / (fname or "video.mp4"))
            out, what = prepare_video(path, tuple(VIDEO_SIZE), limit, out, fit)
        except Exception as e:
            return False, f"✗ {name}: {e}", None
        return True, f"✓ {name}: was {desc}{dur}, {size / 1024 / 1024:.2f} MB → {what}", out
    return False, "Unknown asset kind.", None
CONFIG_REF_RE = re.compile(r"screen_configs/([A-Za-z0-9_.\-]+)")
CONFIG_PREVIEW_MAX = 64 * 1024
SOURCE_MARKER = ".garw_source.json"   # written inside each dash folder installed from GitHub


def enc_marker_path(name: str) -> str:
    """Provenance for an encrypted add-on installed from GitHub: a hidden file beside Name.enc (the add-on
    itself can't hold a marker). Hidden and not ending in .enc, so the firmware never sees it as a screen."""
    return f"{LIBRARY_DIR}/.{name}.enc{SOURCE_MARKER}"
CONFIG_DIR = Path.home() / ".garw_genie"
CONFIG_PATH = CONFIG_DIR / "config.json"
_OLD_CONFIG_DIRS = (Path.home() / ".garw_v5_manager", Path.home() / ".garw_uploader")  # earlier names, migrated
ASSETS_DIR_NAME = "assets"
DEFAULT_REPOS_FILE = "default_repos.txt"               # bundled list of dash repos, one URL per line
CACHE_DIR = CONFIG_DIR / "cache"            # downloaded dash zipballs, installable offline
LOG_DIR = CONFIG_DIR / "logs"               # one file per day, every action + every SSH command
# The ccrypt passphrase for firmware packages is NOT stored here. The GARW binary itself launches the
# stock USB updater as "/etc/init.d/K99updater start <passphrase> <ver>", so the tool reads that string
# off the binary on the unit at install time — whatever the firmware author ships is what gets used.
UPDATER_MARKER = "K99updater start "
FIRMWARE_SCRATCH = "/mnt"                   # where the stock updater unpacks (the tar's run script cd's here)
# Firmware 5.97+ has its own updater in the dash app (the phone's UPDATE panel uses it):
# POST the package to http://<unit>/update?name=<file name>, then GET /update for the state.
WEB_UPDATE_PORT = 80
WEB_UPDATE_MIN_VERSION = 5.97             # first firmware with the dash's web updater
WEB_UPDATE_PATH = "/update"
WEB_UPDATE_INSTALL_TIMEOUT = 15 * 60        # seconds the dash may spend installing
WEB_UPDATE_BACK_TIMEOUT = 4 * 60            # seconds to wait for the unit after it reboots itself
INTERNET_PROBE = ("api.github.com", 443)
CONNECT_TIMEOUT = 8  # seconds
HTTP_TIMEOUT = 30
GITHUB_API = "https://api.github.com"  # overridable (tests / GitHub Enterprise)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
IGNORED_PARTS = {"__MACOSX", ".DS_Store", "Thumbs.db", "desktop.ini"}
NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def version_cmd(offset: int) -> str:
    return f"od -A n -t f4 -j {offset} -N 4 {BINARY_PATH}"


VERSION_CMD = version_cmd(VERSION_OFFSETS[0])


# --------------------------------------------------------------------------- #
#  Dash packages & validation
# --------------------------------------------------------------------------- #
@dataclass
class DashPackage:
    zip_path: str                 # where it came from (zip path or repo URL)
    name: str
    files: List[Tuple[str, bytes]] = field(default_factory=list)  # (rel path, data)
    warnings: List[str] = field(default_factory=list)  # user must acknowledge
    notes: List[str] = field(default_factory=list)     # informational only
    source: Optional[dict] = None  # GitHub provenance, written as SOURCE_MARKER
    enc: bool = False              # an encrypted add-on: files == [("<Name>.enc", data)], installed as one file

    @property
    def remote_dir(self) -> str:
        return f"{LIBRARY_DIR}/{self.name}"

    @property
    def remote_enc(self) -> str:
        return f"{LIBRARY_DIR}/{self.name}.enc"

    @property
    def label(self) -> str:
        return f"{self.name}.enc" if self.enc else self.name


class ValidationError(Exception):
    pass


def _is_ignored(parts: Tuple[str, ...]) -> bool:
    """Skip OS junk and anything hidden (dot-prefixed): .DS_Store, .gitattributes,
    .garw_migration_backup/, __MACOSX/, etc. The unit never needs these."""
    return any(p in IGNORED_PARTS or p.startswith(".") for p in parts)


def _check_dash(name: str, files: List[Tuple[str, bytes]], origin: str) -> DashPackage:
    """Validate one dash given its files (paths relative to the dash folder)."""
    if not NAME_RE.match(name):
        raise ValidationError(
            f"Dash name '{name}' contains invalid characters. "
            "Use letters, digits, underscore or dash only."
        )
    qml_name = f"{name}.qml"
    png_name = f"{name}.qml.png"
    pkg = DashPackage(zip_path=origin, name=name, files=list(files))

    # v4 layout guard: v4 dashes were <X>.qml (loader) + <X>_main.qml + <X>_main.qml.png.
    # v5 wants everything merged into <X>.qml, so a *_main.qml at the root means "not
    # converted yet" — refuse rather than install a half-migrated dash.
    v4_mains = sorted(rel for rel, _ in files if "/" not in rel and rel.lower().endswith("_main.qml"))
    if v4_mains:
        raise ValidationError(
            f"{name}: still in the v4 layout — found {', '.join(v4_mains)}. "
            f"v5 needs the dash merged into a single {qml_name} with {png_name} beside it "
            f"(no *_main.qml). Convert the dash first.")

    found_qml = found_png = False
    root_qmls = [rel for rel, _ in files if "/" not in rel and rel.lower().endswith(".qml")]
    for rel, data in files:
        if rel == qml_name:
            found_qml = True
            if not data.strip():
                raise ValidationError(f"{name}/{qml_name} is empty.")
            if "import QtQuick" not in data.decode("utf-8", errors="replace"):
                pkg.warnings.append(
                    f"{name}/{qml_name} does not contain 'import QtQuick' — is it a QML file?")
        elif rel == png_name:
            found_png = True
            if not data.startswith(PNG_MAGIC):
                raise ValidationError(f"{name}/{png_name} is not a real PNG image.")

    problems = []
    if not found_qml:
        hint = ""
        others = [q for q in root_qmls if q != qml_name]
        sub_dashes = sorted({rel.split("/")[0] for rel, _ in files
                             if rel.count("/") == 1 and rel.split("/")[1] == rel.split("/")[0] + ".qml"})
        loose = [rel for rel, _ in files if "/" not in rel]
        if others:
            hint = f"  (found {', '.join(others)} — the folder and .qml names must match)"
        elif sub_dashes:
            hint = (f"\n  '{name}/' looks like a folder of dashes ({', '.join(sub_dashes[:6])}"
                    f"{'…' if len(sub_dashes) > 6 else ''}) but also has loose file(s): "
                    f"{', '.join(loose[:5])}. Remove them or zip the dash folders directly.")
        problems.append(f"Missing {name}/{qml_name}{hint}")
    if not found_png:
        problems.append(f"Missing {name}/{png_name}  (preview image, must be named <name>.qml.png)")
    if problems:
        raise ValidationError("\n".join(problems))
    refs = config_refs(pkg)
    if refs:
        pkg.notes.append(f"{name} keeps its settings in {SCREEN_CONFIGS_DIR}/" + ", ".join(refs))
    return pkg


# -- settings-file annotation: which QML property does each line feed? --------
_PROP_DECL_RE = re.compile(r"^\s*(?:readonly\s+)?property\s+(int|real|double|bool|string|color|var)\s+(\w+)\s*(?::\s*([^\n;]+?))?\s*;?\s*(?://.*)?$", re.M)


def _is_laptimer_config(name: str) -> bool:
    """laptimer_config.txt and the LapTimer's other settings files (not their .bak copies)."""
    n = name.lower()
    return n.startswith("laptimer") and not n.endswith(".bak")


def is_json_config(name: str) -> bool:
    """A dash that keeps its settings as JSON (<name>.json) instead of one value per line."""
    return (name or "").lower().endswith(".json")


def json_problem(text: str) -> Optional[str]:
    """None when `text` is valid JSON, else 'line 4, column 12: Expecting ',' delimiter'."""
    try:
        json.loads(text)
        return None
    except ValueError as e:
        if isinstance(e, json.JSONDecodeError):
            return f"line {e.lineno}, column {e.colno}: {e.msg}"
        return str(e)


def json_line_paths(text: str) -> Dict[int, str]:
    """{0-based line: key path} for each line where a key (or an array item) starts — 'display.units',
    'gauges[2].max'. Works on text that doesn't parse (half-way through an edit) as far as it can."""
    out: Dict[int, str] = {}
    stack: List[list] = []            # frames: [kind 'o'|'a', key or index, expecting a key]
    line = i = 0
    n = len(text)

    def cur() -> str:
        s = ""
        for kind, k, _ in stack:
            if k is None:
                continue
            s += f"[{k}]" if kind == "a" else (("." if s else "") + str(k))
        return s

    while i < n:
        c = text[i]
        if c == "\n":
            line += 1
            i += 1
        elif c in " \t\r:":
            i += 1
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            raw = text[i + 1:j]
            if stack and stack[-1][0] == "o" and stack[-1][2]:
                try:
                    stack[-1][1] = json.loads('"' + raw + '"')
                except ValueError:
                    stack[-1][1] = raw
                stack[-1][2] = False
                out.setdefault(line, cur())
            elif stack and stack[-1][0] == "a":
                out.setdefault(line, cur())
            i = j + 1
        elif c in "{[":
            if stack and stack[-1][0] == "a":
                out.setdefault(line, cur())
            stack.append(["o", None, True] if c == "{" else ["a", 0, False])
            i += 1
        elif c in "}]":
            if stack:
                stack.pop()
            i += 1
        elif c == ",":
            if stack:
                if stack[-1][0] == "o":
                    stack[-1][2] = True
                else:
                    stack[-1][1] += 1
            i += 1
        else:                         # a number, true / false / null
            if stack and stack[-1][0] == "a":
                out.setdefault(line, cur())
            while i < n and text[i] not in ",]}\n":
                i += 1
    return out


def json_lookup(obj, path: str):
    """The value at 'a.b[2].c' in parsed JSON, or raise KeyError / IndexError."""
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        obj = obj[int(part[1:-1])] if part.startswith("[") else obj[part]
    return obj


def qml_props(qml: str) -> Dict[str, dict]:
    """{property name: {'type', 'default'}} declared in a dash's .qml."""
    return {m.group(2): {"type": m.group(1), "default": re.sub(r"\s*//.*$", "", m.group(3) or "").strip().rstrip(";")}
            for m in _PROP_DECL_RE.finditer(qml)}


def parse_config_map(qml: str) -> Dict[int, dict]:
    """
    Map settings-file line index -> {'name', 'type', 'default'} by reading the
    dash's own load/save code. Handles the idioms used across the GARW dashes:
        root.x = pI(rline(7), ...)          var s0 = rline(0); root.x = pI(s0, ...)
        configstring[7] = root.x            root.x = configstring_function(7)
        var vals = [root.a, root.b, ...]    (save order == line order)
    """
    decl = {m.group(2): {"type": m.group(1), "default": re.sub(r"\s*//.*$", "", m.group(3) or "").strip().rstrip(";")}
            for m in _PROP_DECL_RE.finditer(qml)}
    idx: Dict[int, str] = {}

    def put(i, name):
        # ignore helper locals like `s` / `s0`; when the dash declares properties,
        # only accept names that are declared (root.<prop>).
        if not name or i in idx:
            return
        if decl and name not in decl and name != "reserved":
            return
        idx[i] = name

    aliases = {m.group(1): int(m.group(2)) for m in re.finditer(r"var\s+(\w+)\s*=\s*rline\((\d+)\)", qml)}
    for m in re.finditer(r"(?:root\.)?(\w+)\s*=\s*(?:\w+\(\s*)?rline\((\d+)\)", qml):
        put(int(m.group(2)), m.group(1))
    for m in re.finditer(r"(?:root\.)?(\w+)\s*=\s*(?:\w+\(\s*)?(\w+)\s*[,;]", qml):
        if m.group(2) in aliases:                       # root.x = pI(s0, ...)   or   root.x = s0;
            put(aliases[m.group(2)], m.group(1))
    for m in re.finditer(r"configstring\s*\[\s*(\d+)\s*\]\s*=\s*(?:root\.)?(\w+)", qml):
        put(int(m.group(1)), m.group(2))
    for m in re.finditer(r"(?:root\.)?(\w+)\s*=\s*configstring_function\(\s*(\d+)\s*\)", qml):
        put(int(m.group(2)), m.group(1))
    # The save list (var vals = [root.a, root.b, "0", ...]) is in file order: it names every line on its own,
    # and fills the gaps the load code leaves (reserved lines, values read without a property).
    m = re.search(r"var\s+vals\s*=\s*\[(.*?)\];", qml, re.S)
    if m:
        body = re.sub(r"//[^\n]*", "", m.group(1))          # comments may contain commas
        depth, item, items = 0, "", []
        for ch in body:
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
            if ch == "," and depth == 0:
                items.append(item)
                item = ""
            else:
                item += ch
        if item.strip():
            items.append(item)
        names = []
        for it in items:
            mm = re.search(r"root\.(\w+)", it)
            names.append(mm.group(1) if mm else ("reserved" if re.search(r"[\"']\s*0\s*[\"']", it) else ""))
        # only trust it when it agrees with what the load code already named
        if all(names[i] == n for i, n in idx.items() if i < len(names) and names[i] and n != "reserved"):
            for i, n in enumerate(names):
                put(i, n)
    out = {}
    for i, name in idx.items():
        d = decl.get(name, {})
        out[i] = {"name": name, "type": d.get("type", ""), "default": d.get("default", "")}
    return out


def config_refs(pkg: DashPackage) -> List[str]:
    """Settings files this dash's .qml refers to under /opt/IC7/screen_configs."""
    qml = dict(pkg.files).get(f"{pkg.name}.qml", b"")
    refs = (r.rstrip(".") for r in CONFIG_REF_RE.findall(qml.decode("utf-8", errors="replace")))
    return sorted({r for r in refs if r})


def _read_zip_tree(zf: "zipfile.ZipFile"):
    """Return (entries, skipped) where entries = [(parts, info)] minus hidden/OS junk."""
    entries = []
    skipped: Dict[str, int] = {}
    for info in zf.infolist():
        parts = tuple(p for p in info.filename.replace("\\", "/").split("/") if p)
        if not parts:
            continue
        if _is_ignored(parts):
            if not info.is_dir():
                if parts[0] == "__MACOSX":
                    cat = "__MACOSX/ (Finder resource forks)"
                else:
                    hidden = next(p for p in parts if p in IGNORED_PARTS or p.startswith("."))
                    cat = hidden + ("/" if hidden != parts[-1] else "")
                skipped[cat] = skipped.get(cat, 0) + 1
            continue
        if any(p == ".." for p in parts):
            raise ValidationError(f"Unsafe path in zip: {info.filename}")
        entries.append((parts, info))
    return entries, skipped


def _strip_wrapper(entries):
    """If the only top-level folder holds no files of its own, descend into it."""
    top_levels = {p[0] for p, _ in entries}
    if len(top_levels) != 1:
        return entries, None
    top = next(iter(top_levels))
    files_in_top = [p for p, i in entries if not i.is_dir() and len(p) == 2]
    deeper = [p for p, i in entries if not i.is_dir() and len(p) >= 3]
    if not files_in_top and deeper:
        return [(p[1:], i) for p, i in entries if len(p) > 1], top
    return entries, None


def _packages_from_zipfile(zf: "zipfile.ZipFile", origin: str) -> List[DashPackage]:
    entries, skipped = _read_zip_tree(zf)
    if not entries:
        raise ValidationError("The zip is empty.")
    entries, wrapper = _strip_wrapper(entries)
    file_entries = [(p, i) for p, i in entries if not i.is_dir()]

    root_files = [p for p, i in file_entries if len(p) == 1]
    if root_files:
        where = f"in the '{wrapper}/' folder" if wrapper else "at the zip root"
        raise ValidationError(
            f"Loose files found {where}: " + ", ".join(p[0] for p in root_files[:5])
            + "\nEach dash must be in its own folder named after it, e.g.  MyDash/MyDash.qml")

    packages, problems = [], []
    for name in sorted({p[0] for p, _ in entries}):
        files = [("/".join(p[1:]), zf.read(i)) for p, i in file_entries if p[0] == name]
        if not files:
            problems.append(f"Folder '{name}' is empty.")
            continue
        try:
            packages.append(_check_dash(name, files, origin))
        except ValidationError as e:
            problems.append(str(e))
    if problems:
        raise ValidationError("\n".join(problems))

    if wrapper:
        packages[0].notes.append(
            f"Zip has a wrapper folder '{wrapper}/'; using the {len(packages)} folder(s) inside it.")
    if skipped:
        total = sum(skipped.values())
        detail = ", ".join(f"{n}× {cat}" for cat, n in sorted(skipped.items(), key=lambda kv: -kv[1]))
        packages[0].notes.append(
            f"Not uploading {total} hidden/OS file(s): {detail}. "
            "(__MACOSX and .DS_Store are added by Finder and are harmless.)")
    return packages


def validate_zip(zip_path: str) -> List[DashPackage]:
    """
    Inspect a zip and return one DashPackage per dash folder.

        MyDash.zip            Screens.zip              library.zip (Finder wrapper)
        └── MyDash/           ├── GTDash/              └── library/
            ├── MyDash.qml    │   ├── GTDash.qml           ├── GTDash/…
            └── MyDash.qml.png│   └── GTDash.qml.png       └── LFA/…
                              └── LFA/…
    Every folder must pass or ValidationError lists all problems.
    """
    if not os.path.isfile(zip_path):
        raise ValidationError(f"File not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValidationError("That file is not a valid .zip archive.")
    with zipfile.ZipFile(zip_path) as zf:
        return _packages_from_zipfile(zf, zip_path)


# --------------------------------------------------------------------------- #
#  Config (repo list, settings)
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG = {"repos": [], "github_token": "", "after_changes": "restart", "removed_defaults": [],
                  "image_fit": "letterbox",   # Boot & Logo Screens: letterbox | crop | stretch
                  "ssh_user": USERNAME, "ssh_password": PASSWORD,   # login for the unit (editable in the header)
                  "wifi_ssid": TARGET_SSID, "wifi_password": WIFI_PASSWORD,
                  "auto_check_minutes": 30,   # unused since 5.12: GitHub is checked automatically only on the first launch
                  "retro_font": False}  # 8-bit Press Start 2P UI font; toggle in the header


FILE_LOG = logging.getLogger("garw_genie")
_LOG_PATH: Optional[Path] = None


def setup_file_log() -> Optional[Path]:
    """Append everything the app does to ~/.garw_genie/logs/garw_genie_YYYY-MM-DD.log
    (kept 30 days). Called once at startup; safe to call again."""
    global _LOG_PATH
    if FILE_LOG.handlers:
        return _LOG_PATH
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / "garw_genie.log"
        h = logging.handlers.TimedRotatingFileHandler(path, when="midnight", backupCount=30, encoding="utf-8")
        h.suffix = "%Y-%m-%d"
        h.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-5s  %(message)s", "%Y-%m-%d %H:%M:%S"))
        FILE_LOG.addHandler(h)
        FILE_LOG.setLevel(logging.DEBUG)
        FILE_LOG.propagate = False
        _LOG_PATH = path
        FILE_LOG.info("=" * 70)
        FILE_LOG.info("%s v%s starting  (python %s, %s)", APP_NAME, APP_VERSION, platform.python_version(), platform.platform())
        return path
    except OSError:
        return None


def open_folder(path: Path) -> None:
    """Reveal a folder in Finder / Explorer / the desktop file manager."""
    try:
        if platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        elif platform.system() == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        pass


def app_dir() -> Path:
    """Folder holding the script — or, in a PyInstaller build, the executable."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        for parent in exe.parents:              # macOS: climb out of Foo.app/Contents/MacOS/
            if parent.suffix == ".app":
                return parent.parent
        return exe.parent
    return Path(__file__).resolve().parent


def default_repos_paths() -> List[Path]:
    """Where default_repos.txt may live, most-editable first: next to the app, then
    inside a PyInstaller bundle, then the user's config folder."""
    paths = [app_dir() / DEFAULT_REPOS_FILE]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        paths.append(Path(bundle) / DEFAULT_REPOS_FILE)
    paths.append(CONFIG_DIR / DEFAULT_REPOS_FILE)
    return paths


def load_default_repos() -> List[str]:
    """URLs from the first default_repos.txt found. '#' starts a comment; blank lines ignored."""
    for path in default_repos_paths():
        if path.is_file():
            urls = []
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    urls.append(line)
            return urls
    return []


def merge_default_repos(cfg: dict) -> List[str]:
    """Add bundled default repos that aren't tracked yet (and weren't deliberately
    removed by the user). Returns the labels added."""
    added = []
    removed = set(cfg.get("removed_defaults", []))
    known = {d.get("url") for d in cfg["repos"]}
    for url in load_default_repos():
        try:
            entry = RepoEntry.from_url(url)
        except GitHubError:
            continue
        if entry.url in known or entry.url in removed:
            continue
        d = entry.to_dict()
        d["default"] = True
        cfg["repos"].append(d)
        known.add(entry.url)
        added.append(entry.label)
    return added


def _migrate_old_config():
    if CONFIG_DIR.exists():
        return
    for old in _OLD_CONFIG_DIRS:
        if old.exists():
            try:
                import shutil
                shutil.copytree(old, CONFIG_DIR)
            except OSError:
                pass
            return


def asset_path(name: str) -> Optional[Path]:
    """Find a bundled asset (logo/icon) next to the script, in a PyInstaller bundle, or beside the app."""
    candidates = [app_dir() / ASSETS_DIR_NAME / name, app_dir() / name]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates += [Path(bundle) / ASSETS_DIR_NAME / name, Path(bundle) / name]
    if not getattr(sys, "frozen", False):
        candidates.append(Path(__file__).resolve().parent / ASSETS_DIR_NAME / name)
    return next((c for c in candidates if c.is_file()), None)


BUNDLED_DASHES_DIR = "dashes"          # dashes shipped inside GARW Genie (e.g. ServiceDash)


def bundled_dash_dir(name: str) -> Optional[Path]:
    """A dash folder shipped with GARW Genie (next to the script / app, or inside a PyInstaller bundle)."""
    candidates = [app_dir() / BUNDLED_DASHES_DIR / name]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / BUNDLED_DASHES_DIR / name)
    if not getattr(sys, "frozen", False):
        candidates.append(Path(__file__).resolve().parent / BUNDLED_DASHES_DIR / name)
    return next((c for c in candidates if (c / f"{name}.qml").is_file()), None)


def load_config() -> dict:
    _migrate_old_config()
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            raise ValueError
    except (OSError, ValueError):
        cfg = {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    merged["repos"] = [r for r in merged.get("repos", []) if isinstance(r, dict) and r.get("url")]
    apply_credentials(merged.get("ssh_user"), merged.get("ssh_password"))
    apply_wifi(merged.get("wifi_ssid"), merged.get("wifi_password"))
    return merged


def apply_wifi(ssid: Optional[str], password: Optional[str]) -> None:
    global TARGET_SSID, WIFI_PASSWORD
    if ssid:
        TARGET_SSID = ssid
    if password is not None:
        WIFI_PASSWORD = password


def _wifi_joined(ssid: str, wait_s: float = 20.0) -> bool:
    """Poll until the machine reports `ssid` or the unit answers (macOS may hide the SSID)."""
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        cur = current_ssid() or ""
        if cur == ssid or unit_reachable(timeout=1.0):
            return True
        time.sleep(1.0)
    return False


def open_wifi_settings() -> bool:
    """Open the OS Wi-Fi picker so the user can choose the network by hand. Best effort."""
    system = platform.system()
    try:
        if system == "Darwin":
            for target in ("x-apple.systempreferences:com.apple.wifi-settings-extension",
                           "/System/Library/PreferencePanes/Network.prefPane"):
                if subprocess.run(["open", target], capture_output=True, timeout=8).returncode == 0:
                    return True
        elif system == "Windows":
            return subprocess.run(["cmd", "/c", "start", "ms-availablenetworks:"], capture_output=True, timeout=8).returncode == 0
        else:
            return subprocess.run(["nm-connection-editor"], capture_output=True, timeout=8).returncode == 0
    except Exception:
        pass
    return False


def join_wifi(ssid: str, password: str, log=None) -> Tuple[bool, str]:
    """Ask the OS to join a Wi-Fi network, then verify it actually happened. Returns (ok, message).
    `log` (optional) receives every raw OS reply so 'nothing happened' is always explained."""
    system = platform.system()
    say = log or (lambda *_: None)
    try:
        if system == "Darwin":
            ports = subprocess.run(["networksetup", "-listallhardwareports"], capture_output=True, text=True, timeout=8).stdout
            dev = "en0"
            m = re.search(r"Hardware Port: (?:Wi-Fi|AirPort)\s*\nDevice: (\w+)", ports)
            if m:
                dev = m.group(1)
            # Make sure the radio is on, then ask for the network.
            subprocess.run(["networksetup", "-setairportpower", dev, "on"], capture_output=True, text=True, timeout=8)
            cmd = ["networksetup", "-setairportnetwork", dev, ssid, password]
            say(f"$ networksetup -setairportnetwork {dev} {ssid} ********")
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            out = (r.stdout + r.stderr).strip()
            say(f"  networksetup exit {r.returncode}: {out or '(no output)'}")
            bad = r.returncode != 0 or "Could not" in out or "Failed" in out or "Error" in out
            if not bad:
                say(f"  Waiting for '{ssid}' to come up …")
                if _wifi_joined(ssid):
                    return True, f"Joined '{ssid}' on {dev}."
                out = out or (f"macOS accepted the request but never joined '{ssid}'. Recent macOS versions "
                              "often ignore this command unless the app has Location Services permission.")
            return False, out or "networksetup failed"
        if system == "Windows":
            import tempfile
            import xml.sax.saxutils as su
            xml = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
  <name>{su.escape(ssid)}</name>
  <SSIDConfig><SSID><name>{su.escape(ssid)}</name></SSID></SSIDConfig>
  <connectionType>ESS</connectionType><connectionMode>manual</connectionMode>
  <MSM><security>
    <authEncryption><authentication>WPA2PSK</authentication><encryption>AES</encryption><useOneX>false</useOneX></authEncryption>
    <sharedKey><keyType>passPhrase</keyType><protected>false</protected><keyMaterial>{su.escape(password)}</keyMaterial></sharedKey>
  </security></MSM>
</WLANProfile>"""
            with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8") as fh:
                fh.write(xml)
                path = fh.name
            try:
                r1 = subprocess.run(["netsh", "wlan", "add", "profile", f"filename={path}", "user=current"],
                                    capture_output=True, text=True, timeout=20)
                say(f"  netsh add profile exit {r1.returncode}: {(r1.stdout + r1.stderr).strip()}")
                r2 = subprocess.run(["netsh", "wlan", "connect", f"name={ssid}"], capture_output=True, text=True, timeout=20)
                say(f"  netsh connect exit {r2.returncode}: {(r2.stdout + r2.stderr).strip()}")
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            out = (r1.stdout + r2.stdout + r1.stderr + r2.stderr).strip()
            if r2.returncode == 0 and _wifi_joined(ssid):
                return True, f"Joined '{ssid}'."
            return False, out or f"Windows did not join '{ssid}'."
        r = subprocess.run(["nmcli", "dev", "wifi", "connect", ssid, "password", password],
                           capture_output=True, text=True, timeout=45)
        out = (r.stdout + r.stderr).strip()
        say(f"  nmcli exit {r.returncode}: {out}")
        return r.returncode == 0, out
    except FileNotFoundError as e:
        return False, f"Wi-Fi tool not found: {e}"
    except subprocess.TimeoutExpired:
        return False, "Timed out asking the OS to join the network."
    except Exception as e:  # pragma: no cover
        return False, str(e)


# -- "Open SSH": a terminal on this computer, logged in to the unit ------------------------------------
# The unit's host key changes with every firmware reflash, and its old dropbear may only offer ssh-rsa host keys
# (switched off by default in OpenSSH 8.8+): don't remember the key, and accept ssh-rsa.
SSH_TERMINAL_OPTS = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile={null}",
                     "-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "LogLevel=ERROR"]


def _ssh_args(host: str, port: int, user: str, null: str) -> List[str]:
    return [o.format(null=null) for o in SSH_TERMINAL_OPTS] + ["-p", str(port), f"{user}@{host}"]


def _expect_script(host: str, port: int, user: str, password: str) -> str:
    """A one-use expect script that logs in with the password, hands the session over, and deletes itself
    as soon as it has started (the password is never on a command line)."""
    def tcl(v: str) -> str:                     # a Tcl double-quoted word, nothing substituted
        return '"' + "".join("\\" + c if c in '\\"$[]{}' else c for c in v) + '"'
    args = " ".join(tcl(a) for a in _ssh_args(host, port, user, "/dev/null"))
    fd, path = tempfile.mkstemp(prefix="garw_ssh_", suffix=".exp")
    with os.fdopen(fd, "w") as fh:
        fh.write("set timeout 20\n"
                 "file delete [info script]\n"
                 f"set pw {tcl(password)}\n"
                 f"spawn ssh {args}\n"
                 "expect {\n"
                 "  -re {(?i)password:} { send -- \"$pw\\r\" }\n"
                 "  timeout { puts \"\\nNo password prompt from the unit.\" }\n"
                 "  eof { exit 1 }\n"
                 "}\n"
                 "interact\n")
    os.chmod(path, 0o600)
    return path


def open_ssh_terminal(host: str, port: int, user: str, password: str) -> Tuple[str, bool]:
    """Open a terminal window on this computer with an SSH session to the unit.
    Returns (what happened, password_needs_pasting). macOS: Terminal + expect (built in), so it logs straight
    in. Windows: Windows' own ssh in a cmd window (logs straight in on Windows 11; the caller also puts the
    password on the clipboard for older ssh that asks in the window). Linux: the desktop's terminal, with sshpass or expect if installed."""
    ssh = shutil.which("ssh")
    if sys.platform == "darwin":
        if shutil.which("expect"):
            cmd = f"expect {_sq(_expect_script(host, port, user, password))}"
            paste = False
        else:
            cmd = "ssh " + " ".join(_sq(a) for a in _ssh_args(host, port, user, "/dev/null"))
            paste = True
        script = f'tell application "Terminal" to do script "{cmd.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
        subprocess.Popen(["osascript", "-e", script, "-e", 'tell application "Terminal" to activate'])
        return f"Opened Terminal: ssh {user}@{host}", paste
    if os.name == "nt":
        ssh = ssh or next((p for p in (os.path.expandvars(r"%SystemRoot%\System32\OpenSSH\ssh.exe"),) if os.path.isfile(p)), None)
        if not ssh:
            raise RuntimeError("No SSH client found. Turn on Windows' own one (Settings → System → Optional features → "
                               "OpenSSH Client), then try again.")
        # Windows' ssh can't take a password on the command line, but asks an SSH_ASKPASS helper when told to
        # (OpenSSH 8.4+, Windows 11). The helper just prints a temp file; both are removed a minute later.
        # Older Windows ignores this and asks in the window: the caller puts the password on the clipboard.
        tmp = tempfile.mkdtemp(prefix="garw_ssh_")
        pwfile, helper = os.path.join(tmp, "pw.txt"), os.path.join(tmp, "askpass.cmd")
        with open(pwfile, "w", encoding="utf-8", newline="") as fh:
            fh.write(password)
        with open(helper, "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write(f'@type "{pwfile}"\n')
        threading.Timer(60, shutil.rmtree, args=(tmp, True)).start()
        env = dict(os.environ, SSH_ASKPASS=helper, SSH_ASKPASS_REQUIRE="force")
        args = subprocess.list2cmdline([ssh] + _ssh_args(host, port, user, "NUL"))
        subprocess.Popen(f'start "GARW SSH {user}@{host}" cmd /s /k "{args}"', shell=True, env=env)
        return f"Opened a command window: ssh {user}@{host}", True
    # Linux and others
    if not ssh:
        raise RuntimeError("No ssh command found on this computer (install openssh-client).")
    if shutil.which("sshpass"):
        fd, pwfile = tempfile.mkstemp(prefix="garw_ssh_")
        with os.fdopen(fd, "w") as fh:
            fh.write(password)
        inner = f"sshpass -f {_sq(pwfile)} ssh " + " ".join(_sq(a) for a in _ssh_args(host, port, user, "/dev/null"))
        inner = f"(sleep 5; rm -f {_sq(pwfile)}) & {inner}"
        paste = False
    elif shutil.which("expect"):
        inner, paste = f"expect {_sq(_expect_script(host, port, user, password))}", False
    else:
        inner, paste = "ssh " + " ".join(_sq(a) for a in _ssh_args(host, port, user, "/dev/null")), True
    for term, flag in (("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"),
                       ("xfce4-terminal", "-x"), ("xterm", "-e")):
        if shutil.which(term):
            subprocess.Popen([term, flag, "sh", "-c", inner + "; exec $SHELL"])
            return f"Opened {term}: ssh {user}@{host}", paste
    raise RuntimeError("No terminal program found (tried x-terminal-emulator, gnome-terminal, konsole, xfce4-terminal, xterm).")


def apply_credentials(user: Optional[str], password: Optional[str]) -> None:
    """Make the configured unit login the default for every new IC7Device."""
    global USERNAME, PASSWORD
    if user:
        USERNAME = user
    if password is not None:
        PASSWORD = password


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_PATH)


# --------------------------------------------------------------------------- #
#  GitHub
# --------------------------------------------------------------------------- #
class GitHubError(Exception):
    pass


GITHUB_URL_RE = re.compile(
    r"^(?:https?://(?:www\.)?github\.com/|git@github\.com:)"
    r"(?P<owner>[A-Za-z0-9_.\-]+)/(?P<repo>[A-Za-z0-9_.\-]+?)(?:\.git)?"
    r"(?:/tree/(?P<branch>[^/\s]+))?/?\s*$"
)


def parse_github_url(url: str) -> Tuple[str, str, Optional[str]]:
    """'https://github.com/o/r', 'https://github.com/o/r/tree/dev', 'git@github.com:o/r.git'
    -> (owner, repo, branch-or-None). Also accepts bare 'owner/repo'."""
    url = url.strip()
    m = GITHUB_URL_RE.match(url)
    if not m:
        m2 = re.match(r"^(?P<owner>[A-Za-z0-9_.\-]+)/(?P<repo>[A-Za-z0-9_.\-]+)$", url)
        if not m2:
            raise GitHubError(f"Not a GitHub repository URL: {url}")
        return m2["owner"], m2["repo"], None
    return m["owner"], m["repo"], m["branch"]


RATE = {"remaining": None, "limit": None, "reset": None}   # last seen X-RateLimit-* headers


def _note_rate(headers) -> None:
    try:
        rem, lim, rst = headers.get("X-RateLimit-Remaining"), headers.get("X-RateLimit-Limit"), headers.get("X-RateLimit-Reset")
        if rem is not None:
            RATE.update(remaining=int(rem), limit=int(lim or 0), reset=int(rst or 0))
    except (TypeError, ValueError):
        pass


_SSL_CTX: Optional[ssl.SSLContext] = None


def ssl_context() -> ssl.SSLContext:
    """An SSL context that can actually verify github.com. A PyInstaller-frozen app (and python.org
    Python on macOS) ships without a CA bundle, so the default context fails with
    CERTIFICATE_VERIFY_FAILED. Order: certifi (bundled with the app) → the OS bundle → default."""
    global _SSL_CTX
    if _SSL_CTX is not None:
        return _SSL_CTX
    cafile = os.environ.get("SSL_CERT_FILE") or None    # standard override, e.g. behind a corporate proxy
    if cafile and not os.path.isfile(cafile):
        cafile = None
    try:
        if not cafile:
            import certifi
            cafile = certifi.where()
    except Exception:
        for cand in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
            if os.path.isfile(cand):
                cafile = cand
                break
    ctx = ssl.create_default_context(cafile=cafile)
    if platform.system() == "Darwin" and not cafile:
        # last resort: export the system keychain roots (works even without certifi)
        try:
            pem = subprocess.run(["security", "find-certificate", "-a", "-p",
                                  "/System/Library/Keychains/SystemRootCertificates.keychain"],
                                 capture_output=True, text=True, timeout=10).stdout
            if "BEGIN CERTIFICATE" in pem:
                ctx.load_verify_locations(cadata=pem)
        except Exception:
            pass
    _SSL_CTX = ctx
    return ctx


def _http_request(url: str, token: str = "", accept: str = "application/vnd.github+json",
                  etag: Optional[str] = None):
    """-> (status, headers, body). With `etag`, a 304 Not Modified comes back as
    (304, headers, b'') — and per GitHub's rules a 304 does NOT count against the rate limit."""
    req = urllib.request.Request(url, headers={
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        "Accept": accept,
    })
    token = token or os.environ.get("GITHUB_TOKEN", "")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if etag:
        req.add_header("If-None-Match", etag)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ssl_context()) as resp:
            _note_rate(resp.headers)
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        _note_rate(e.headers)
        if e.code == 304:
            return 304, e.headers, b""
        if e.code == 404:
            raise GitHubError(f"Not found on GitHub (404): {url}\nIs the repo public and the URL correct?")
        if e.code in (403, 429):
            reset = e.headers.get("X-RateLimit-Reset")
            when = ""
            if reset and reset.isdigit():
                when = " (resets " + datetime.fromtimestamp(int(reset)).strftime("%H:%M") + ")"
            raise GitHubError(f"GitHub rate limit or access denied ({e.code}){when}. "
                              "Add a token to config.json 'github_token' to raise the limit.")
        raise GitHubError(f"GitHub returned HTTP {e.code} for {url}")
    except urllib.error.URLError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
            raise GitHubError("Cannot verify GitHub's certificate — this computer's Python has no CA bundle. "
                              "Run:  pip install certifi   (the standalone app bundles it).")
        raise GitHubError(f"Cannot reach GitHub: {e.reason}")


def _http_get(url: str, token: str = "", accept: str = "application/vnd.github+json") -> bytes:
    return _http_request(url, token, accept)[2]


def gh_api(path: str, token: str = "") -> dict:
    return json.loads(_http_get(f"{GITHUB_API}{path}", token).decode("utf-8"))


# ---------------------------------------------------------------------------------------------------
# Self-update from GitHub releases
# ---------------------------------------------------------------------------------------------------
APP_REPO = "dustinsterk/GARWGenie"     # releases are built by .github/workflows/build.yml on a v* tag


def version_tuple(v: str) -> Tuple[int, ...]:
    """'v5.15.0' / '5.15' / 'GARW Genie 5.15.1' -> (5, 15, 0) / (5, 15, 0) / (5, 15, 1)."""
    nums = [int(x) for x in re.findall(r"\d+", v or "")[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def is_newer_version(tag: str, current: str = APP_VERSION) -> bool:
    return bool(re.search(r"\d", tag or "")) and version_tuple(tag) > version_tuple(current)


def latest_app_release(token: str = "") -> Optional[dict]:
    """The newest published (non-draft, non-prerelease) GARW Genie release, or None if there is none."""
    try:
        r = gh_api(f"/repos/{APP_REPO}/releases/latest", token)
    except GitHubError as e:
        if "404" in str(e):
            return None
        raise
    return {"tag": r.get("tag_name") or "", "name": r.get("name") or r.get("tag_name") or "",
            "url": r.get("html_url") or f"https://github.com/{APP_REPO}/releases/latest",
            "notes": (r.get("body") or "").strip(),
            "assets": [{"name": a.get("name", ""), "size": int(a.get("size") or 0), "api_url": a.get("url", ""),
                        "download_url": a.get("browser_download_url", "")} for a in r.get("assets") or []]}


def pick_update_asset(assets: List[dict], system: Optional[str] = None) -> Optional[dict]:
    """The release file for this platform: the Windows .exe, or the macOS .app zip."""
    system = system or platform.system()
    if system == "Windows":
        exes = [a for a in assets if a["name"].lower().endswith(".exe")]
        return next((a for a in exes if "genie" in a["name"].lower()), exes[0] if exes else None)
    if system == "Darwin":
        return next((a for a in assets if a["name"].lower().endswith(".zip") and "mac" in a["name"].lower()), None)
    return None


class _NoAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    """Release files redirect to a signed storage URL that rejects a second credential: drop the token
    when the redirect leaves GitHub's API host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


def download_release_asset(asset: dict, dest: Path, token: str = "", progress=None) -> Path:
    """Stream a release file to `dest` (via a .part file), checking the size GitHub reported."""
    token = token or os.environ.get("GITHUB_TOKEN", "")
    if token and asset.get("api_url"):
        url, accept = asset["api_url"], "application/octet-stream"     # works for private repos too
    else:
        url, accept = asset["download_url"], "application/octet-stream"
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}", "Accept": accept})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    opener = urllib.request.build_opener(_NoAuthOnRedirect, urllib.request.HTTPSHandler(context=ssl_context()))
    part = Path(str(dest) + ".part")
    total = int(asset.get("size") or 0)
    got = 0
    try:
        with opener.open(req, timeout=60) as resp, open(part, "wb") as fh:
            total = total or int(resp.headers.get("Content-Length") or 0)
            while True:
                chunk = resp.read(1 << 18)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if progress and total:
                    progress(got / total)
    except urllib.error.HTTPError as e:
        part.unlink(missing_ok=True)
        raise GitHubError(f"Download failed: HTTP {e.code}")
    except urllib.error.URLError as e:
        part.unlink(missing_ok=True)
        raise GitHubError(f"Download failed: {e.reason}")
    if total and got != total:
        part.unlink(missing_ok=True)
        raise GitHubError(f"Download incomplete ({got:,} of {total:,} bytes)")
    os.replace(part, dest)
    return dest


def swap_windows_exe(exe: Path, new: Path) -> Path:
    """Put `new` in place of the running `exe`. Windows lets a running .exe be renamed (not deleted), so
    the old one becomes '<name>.old.exe' and is removed on the next start. Returns the old file's path."""
    with open(new, "rb") as fh:
        if fh.read(2) != b"MZ":
            raise RuntimeError("The downloaded file is not a Windows program.")
    old = exe.with_name(exe.stem + ".old.exe")
    if old.exists():
        old.unlink()
    os.replace(exe, old)
    try:
        os.replace(new, exe)
    except Exception:
        os.replace(old, exe)                     # put the running copy back
        raise
    return old


def _extract_app_zip(zip_path: Path, into: Path) -> None:
    if shutil.which("ditto"):                    # macOS: keeps symlinks, permissions and the code signature
        r = subprocess.run(["ditto", "-x", "-k", str(zip_path), str(into)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"Could not unpack the update: {r.stderr.strip()}")
        return
    with zipfile.ZipFile(zip_path) as z:         # elsewhere (tests): plain unzip, keeping exec bits
        for info in z.infolist():
            z.extract(info, into)
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                os.chmod(into / info.filename, mode)


def swap_macos_app(app: Path, zip_path: Path) -> Path:
    """Unpack the release zip next to the running .app (same volume), then swap the bundles. The old one is
    kept as a hidden '.<name>.old' beside it and removed on the next start. Returns the new app path."""
    staging = app.parent / f".garw_genie_update_{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        _extract_app_zip(zip_path, staging)
        apps = sorted(staging.rglob("*.app"), key=lambda p: len(p.parts))
        if not apps:
            raise RuntimeError("The update zip has no .app inside.")
        new_app = apps[0]
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(new_app)], capture_output=True) \
            if shutil.which("xattr") else None
        old = app.parent / f".{app.name}.old"
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
        os.replace(app, old)
        try:
            os.replace(new_app, app)
        except Exception:
            os.replace(old, app)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return app


def running_app_path() -> Optional[Path]:
    """The file or bundle a self-update replaces: the .exe on Windows, the .app on macOS; None from source."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    if platform.system() == "Darwin":
        for parent in exe.parents:
            if parent.suffix == ".app":
                return parent
        return None
    return exe if platform.system() == "Windows" else None


def cleanup_previous_update() -> None:
    """Remove what the last self-update left behind (the old .exe / old .app)."""
    target = running_app_path()
    if target is None:
        return
    try:
        if platform.system() == "Windows":
            target.with_name(target.stem + ".old.exe").unlink(missing_ok=True)
        else:
            old = target.parent / f".{target.name}.old"
            if old.exists():
                shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass


def gh_default_branch(owner: str, repo: str, token: str = "") -> str:
    return gh_api(f"/repos/{owner}/{repo}", token).get("default_branch", "main")


def gh_latest_commit(owner: str, repo: str, branch: str, token: str = "",
                     etag: Optional[str] = None) -> Optional[dict]:
    """-> {'sha', 'short', 'date' (ISO), 'message' (first line), 'author', 'etag'},
    or None when `etag` is given and GitHub answers 304 Not Modified (free of charge)."""
    status, headers, body = _http_request(f"{GITHUB_API}/repos/{owner}/{repo}/commits/{branch}", token, etag=etag)
    if status == 304:
        return None
    data = json.loads(body.decode("utf-8"))
    commit = data.get("commit", {})
    return {
        "sha": data["sha"],
        "short": data["sha"][:7],
        "date": (commit.get("committer") or commit.get("author") or {}).get("date", ""),
        "message": (commit.get("message") or "").splitlines()[0][:100],
        "author": (commit.get("author") or {}).get("name", ""),
        "etag": headers.get("ETag"),
    }


def gh_download_zip(owner: str, repo: str, ref: str, token: str = "") -> bytes:
    """
    Repository snapshot at `ref` (a sha or branch) as zip bytes.
    The API zipball endpoint answers 415 to a non-JSON Accept header, so use the
    default one (it 302-redirects to codeload, which urllib follows). If the API
    route fails for any reason, fall back to codeload directly.
    """
    try:
        data = _http_get(f"{GITHUB_API}/repos/{owner}/{repo}/zipball/{ref}", token)
    except GitHubError as api_err:
        if GITHUB_API != "https://api.github.com":
            raise
        try:
            data = _http_get(f"https://codeload.github.com/{owner}/{repo}/zip/{ref}", token, accept="*/*")
        except GitHubError:
            raise api_err
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise GitHubError(f"GitHub did not return a zip archive for {owner}/{repo}@{ref[:7]}.")
    return data


def packages_from_github_zip(zip_bytes: bytes, source: dict) -> List[DashPackage]:
    """
    A GitHub zipball is  <repo>-<sha>/<repo contents>.  Accepted, and freely combined:
      * one dash per repo: <Name>.qml + <Name>.qml.png at the repo root
        (the dash is named after the .qml, not the repo)
      * dash folders (same rules as an uploaded zip)
      * encrypted add-ons <Name>.enc — any number, at the repo root and/or one level down in folders that
        hold no .qml (e.g. RaceX/RaceX.enc, or addons/A.enc + addons/B.enc), so one repo can be a library
    Each package gets `source` (dash folders also a SOURCE_MARKER file) for provenance.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        entries, _ = _read_zip_tree(zf)
        if not entries:
            raise ValidationError("The repository is empty.")
        # GitHub always wraps the tree in one folder; strip it unconditionally.
        top = {p[0] for p, _ in entries}
        if len(top) == 1:
            entries = [(p[1:], i) for p, i in entries if len(p) > 1]
        file_entries = [(p, i) for p, i in entries if not i.is_dir()]

        # Encrypted add-ons (<Name>.enc) install as single files beside the dash folders. They may sit at the
        # repo root or one level down in a folder that is not a dash (no .qml in it) — so a repo can be a whole
        # library of add-ons, alone or next to dashes. Such add-on folders are not dash folders.
        qml_folders = {p[0] for p, _ in file_entries if len(p) >= 2 and p[-1].lower().endswith(".qml")}
        enc_folders = {p[0] for p, _ in file_entries
                       if len(p) == 2 and p[1].lower().endswith(".enc") and p[0] not in qml_folders}
        enc_pkgs, seen = [], {}
        for p, i in file_entries:
            if p[-1].lower().endswith(".enc") and (len(p) == 1 or (len(p) == 2 and p[0] in enc_folders)):
                ename = p[-1][:-4]
                where = "/".join(p)
                if not NAME_RE.match(ename):
                    raise ValidationError(f"Add-on file name '{where}' has invalid characters "
                                          "(letters, digits, '-' and '_' only).")
                if ename.lower() in seen:
                    raise ValidationError(f"Two add-ons are called {ename}.enc ({seen[ename.lower()]} and {where}) — "
                                          "names must be unique; each one is a screen on the unit.")
                seen[ename.lower()] = where
                enc_pkgs.append(DashPackage(source.get("url", "github"), ename,
                                            files=[(f"{ename}.enc", zf.read(i))], enc=True))
        file_entries = [(p, i) for p, i in file_entries
                        if not (len(p) == 1 and p[0].lower().endswith(".enc")) and not (len(p) >= 2 and p[0] in enc_folders)]

        root_qml = [p[0] for p, _ in file_entries if len(p) == 1 and p[0].lower().endswith(".qml")]
        pairs = [q for q in root_qml if any(len(p) == 1 and p[0] == q + ".png" for p, _ in file_entries)]
        v4_mains = [q for q in root_qml if q.lower().endswith("_main.qml")]
        if v4_mains:
            raise ValidationError(
                "Repo is still in the v4 layout — found " + ", ".join(sorted(v4_mains)) + ". "
                "v5 needs the dash merged into a single <Name>.qml with <Name>.qml.png beside it "
                "(no *_main.qml). Convert the dash first.")

        origin = source.get("url", "github")
        if pairs:
            # Layout 1: dash at the repo root.
            if len(pairs) > 1:
                raise ValidationError(
                    "Repo root has several <Name>.qml/<Name>.qml.png pairs: " + ", ".join(pairs)
                    + ". One dash per repo, or put each dash in its own folder.")
            name = pairs[0][:-4]
            files = [("/".join(p), zf.read(i)) for p, i in file_entries]
            pkgs = [_check_dash(name, files, origin)]
        elif enc_pkgs and not any(len(p) >= 2 for p, _ in file_entries):
            # Layout 3: just encrypted add-on(s) (plus README / LICENSE).
            pkgs = []
        else:
            # Layout 2: folders of dashes. Loose files at the root (README, LICENSE) are fine here.
            names = sorted({p[0] for p, _ in file_entries if len(p) >= 2})
            if not names:
                raise ValidationError(
                    "No dash found: expected <Name>.qml and <Name>.qml.png at the repo root, "
                    "dash folders, or an encrypted add-on <Name>.enc at the root.")
            pkgs, problems = [], []
            for name in names:
                files = [("/".join(p[1:]), zf.read(i)) for p, i in file_entries if p[0] == name]
                try:
                    pkgs.append(_check_dash(name, files, origin))
                except ValidationError as e:
                    problems.append(str(e))
            if problems and not pkgs and not enc_pkgs:
                raise ValidationError("\n".join(problems))
            if problems:
                (pkgs or enc_pkgs)[0].notes.append("Ignored non-dash folder(s): " + "; ".join(
                    p.splitlines()[0] for p in problems))

    clash = sorted({p.name for p in pkgs} & {e.name for e in enc_pkgs})
    if clash:
        raise ValidationError("The repo has both a dash and an encrypted add-on called " + ", ".join(clash)
                              + " — they would claim the same screen. Keep one.")
    for pkg in pkgs:
        pkg.source = dict(source, dash=pkg.name, tool=f"{APP_NAME} {APP_VERSION}")
        pkg.files.append((SOURCE_MARKER, json.dumps(pkg.source, indent=2).encode("utf-8")))
    for pkg in enc_pkgs:
        pkg.source = dict(source, dash=pkg.name, enc=True, tool=f"{APP_NAME} {APP_VERSION}")
    return pkgs + enc_pkgs


@dataclass
class RepoEntry:
    """A tracked GitHub repo (persisted in config)."""
    url: str
    owner: str
    repo: str
    branch: Optional[str] = None      # None -> default branch (resolved on first check)
    dash: Optional[str] = None        # dash name(s) discovered on install, comma-joined
    latest_sha: Optional[str] = None  # last commit seen on GitHub
    latest_date: Optional[str] = None
    latest_message: Optional[str] = None
    last_checked: Optional[str] = None
    etag: Optional[str] = None        # ETag of the last commit lookup -> free 304 re-checks
    error: Optional[str] = None       # transient, not persisted
    default: bool = False             # came from the bundled default_repos.txt
    selection: Optional[List[str]] = None   # for a repo with several dashes/add-ons: the ones this user installs

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.repo}"

    def all_names(self) -> List[str]:
        return [n.strip() for n in (self.dash or "").split(",") if n.strip()]

    def wanted_names(self) -> List[str]:
        """What this user installs from the repo: everything, or — for a library repo where they ticked
        some — just those (names that left the repo drop out)."""
        names = self.all_names()
        if self.selection is None or len(names) <= 1:
            return names
        return [n for n in names if n in self.selection]

    @classmethod
    def from_url(cls, url: str) -> "RepoEntry":
        owner, repo, branch = parse_github_url(url)
        return cls(url=f"https://github.com/{owner}/{repo}", owner=owner, repo=repo, branch=branch)

    @classmethod
    def from_dict(cls, d: dict) -> "RepoEntry":
        try:
            e = cls.from_url(d["url"])
        except GitHubError:
            return None
        for k in ("branch", "dash", "latest_sha", "latest_date", "latest_message", "last_checked", "etag"):
            if d.get(k):
                setattr(e, k, d[k])
        e.default = bool(d.get("default"))
        if isinstance(d.get("selection"), list):
            e.selection = [str(x) for x in d["selection"]]
        return e

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in
             ("url", "owner", "repo", "branch", "dash", "latest_sha", "latest_date",
              "latest_message", "last_checked", "etag")}
        if getattr(self, "default", False):
            d["default"] = True
        if self.selection is not None:
            d["selection"] = list(self.selection)
        return d

    def check(self, token: str = "") -> dict:
        """Query GitHub; update latest_* fields; return the commit dict (with 'unchanged': True
        when GitHub answered 304 to our ETag — that call did not count against the rate limit)."""
        if not self.branch:
            self.branch = gh_default_branch(self.owner, self.repo, token)
        c = gh_latest_commit(self.owner, self.repo, self.branch, token, etag=self.etag if self.latest_sha else None)
        self.last_checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.error = None
        if c is None:
            return {"sha": self.latest_sha, "short": (self.latest_sha or "")[:7], "date": self.latest_date,
                    "message": self.latest_message or "", "author": "", "unchanged": True}
        self.latest_sha, self.latest_date, self.latest_message = c["sha"], c["date"], c["message"]
        self.etag = c.get("etag")
        c["unchanged"] = False
        return c

    def checked_within(self, minutes: float) -> bool:
        if not self.last_checked:
            return False
        try:
            t = datetime.fromisoformat(self.last_checked.replace("Z", "+00:00"))
        except ValueError:
            return False
        return (datetime.now(timezone.utc) - t).total_seconds() < minutes * 60

    # -- local cache ---------------------------------------------------------
    @property
    def cache_dir(self) -> Path:
        return CACHE_DIR / f"{self.owner}__{self.repo}"

    def cached(self) -> Optional[Tuple[str, Path]]:
        """(sha, zip path) of the newest cached snapshot, or None."""
        if not self.cache_dir.is_dir():
            return None
        zips = sorted(self.cache_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
        return (zips[0].stem, zips[0]) if zips else None

    def cached_sha(self) -> Optional[str]:
        c = self.cached()
        return c[0] if c else None

    def preview_png(self) -> Optional[bytes]:
        """The dash's <Name>.qml.png from the cached snapshot (None if nothing cached / no png)."""
        c = self.cached()
        if not c:
            return None
        try:
            with zipfile.ZipFile(c[1]) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".qml.png")
                         and "__MACOSX" not in n and not os.path.basename(n).startswith(".")]
                if not names:
                    # an add-on repo: the picture lives inside the .enc, which only the unit can read, so a repo
                    # may carry an optional <Name>.png / <Name>.enc.png at its root just for this preview
                    # (it is never copied to the unit)
                    encs = {os.path.basename(n)[:-4].lower() for n in zf.namelist()
                            if n.lower().endswith(".enc") and n.count("/") <= 2}
                    names = [n for n in zf.namelist() if n.count("/") <= 2 and n.lower().endswith(".png")
                             and os.path.basename(n)[:-4].lower().removesuffix(".enc") in encs]
                    names.sort(key=lambda n: (n.count("/"), n.lower()))
                if not names:
                    return None
                names.sort(key=lambda n: (n.count("/"), n))   # the top-most one is the dash
                return zf.read(names[0])
        except (OSError, zipfile.BadZipFile):
            return None

    def is_enc_only(self) -> bool:
        """True when the cached snapshot holds only encrypted add-on(s) (<Name>.enc), no dash."""
        c = self.cached()
        if not c:
            return False
        try:
            with zipfile.ZipFile(c[1]) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
        except (OSError, zipfile.BadZipFile):
            return False
        return any(n.lower().endswith(".enc") for n in names) and not any(n.lower().endswith(".qml") for n in names)

    def is_downloaded(self) -> bool:
        """True when the latest known commit is sitting in the cache."""
        return bool(self.latest_sha) and self.cached_sha() == self.latest_sha

    def download(self, token: str = "", log=lambda m: None) -> Path:
        """Fetch latest_sha into the cache (needs internet). Older snapshots are pruned."""
        if not self.latest_sha:
            self.check(token)
        target = self.cache_dir / f"{self.latest_sha}.zip"
        if target.is_file():
            # Re-validate the cached copy with the *current* rules (they get stricter over
            # time); a stale-but-invalid snapshot is evicted and the error surfaces.
            try:
                pkgs = packages_from_github_zip(target.read_bytes(), {"url": self.url})
            except ValidationError:
                target.unlink(missing_ok=True)
                raise
            self.dash = ", ".join(p.name for p in pkgs)
            log(f"  {self.label}@{self.latest_sha[:7]} already cached (re-validated OK)")
            return target
        log(f"Downloading {self.label}@{self.latest_sha[:7]} ...")
        data = gh_download_zip(self.owner, self.repo, self.latest_sha, token)
        # validate before caching so a broken repo never poisons the cache
        pkgs = packages_from_github_zip(data, {"url": self.url})
        self.dash = ", ".join(p.name for p in pkgs)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        for old in self.cache_dir.glob("*.zip"):
            if old != target:
                old.unlink(missing_ok=True)
        log(f"  cached {len(data):,} bytes → {target}")
        return target

    def validate_cache(self) -> bool:
        """Re-check the newest cached snapshot against the current rules. Evicts and raises
        ValidationError if it no longer qualifies; False if nothing is cached."""
        c = self.cached()
        if not c:
            return False
        sha, path = c
        try:
            pkgs = packages_from_github_zip(path.read_bytes(), {"url": self.url})
        except ValidationError:
            path.unlink(missing_ok=True)
            raise
        self.dash = ", ".join(p.name for p in pkgs)
        return True

    def fetch_packages(self, token: str = "", log=lambda m: None, offline: bool = False) -> List[DashPackage]:
        """
        Packages for install. Uses the cache when it holds latest_sha (or, offline,
        whatever snapshot is cached); downloads otherwise.
        """
        cached = self.cached()
        if cached and (cached[0] == self.latest_sha or not self.latest_sha or offline):
            sha, path = cached
            if self.latest_sha and sha != self.latest_sha:
                log(f"  {self.label}: offline — installing cached {sha[:7]} (GitHub has {self.latest_sha[:7]})")
            else:
                log(f"  {self.label}: using cached {sha[:7]}")
            data = path.read_bytes()
        else:
            if offline:
                raise GitHubError(f"{self.label} is not in the local cache and there is no internet. "
                                  "Press 'Refresh repos' while online first.")
            path = self.download(token, log)
            sha, data = self.latest_sha, path.read_bytes()
        source = {"url": self.url, "owner": self.owner, "repo": self.repo, "branch": self.branch,
                  "sha": sha, "commit_date": self.latest_date if sha == self.latest_sha else None,
                  "installed": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        pkgs = packages_from_github_zip(data, source)
        self.dash = ", ".join(p.name for p in pkgs)
        return pkgs


def repo_status(entry: RepoEntry, installed: Dict[str, dict]) -> str:
    """Human status given the device's installed dashes {name: marker-or-{}}."""
    if entry.error:
        return entry.error if entry.error.startswith("Not a v5") else f"Error: {entry.error}"
    if not entry.latest_sha:
        return "Not checked"
    names = entry.wanted_names()
    if entry.selection is not None and len(entry.all_names()) > 1 and not names:
        return "Nothing chosen — right-click → Choose designs…"
    if not names:
        # Never installed by this tool; see if any installed dash claims this repo.
        names = [n for n, m in installed.items() if m.get("url") == entry.url]
    ready = "  · ready" if entry.is_downloaded() else "  · download first"
    if not names:
        return "Not installed" + ready
    missing = [n for n in names if n not in installed]
    if missing:
        return ("Not installed" + ready) if len(missing) == len(names) else f"Missing on device: {', '.join(missing)}"
    shas = {installed[n].get("sha") for n in names}
    if None in shas or "" in shas:
        return "Installed (no version info — reinstall to track)"
    if shas == {entry.latest_sha}:
        return "Up to date"
    old = ", ".join(sorted(s[:7] for s in shas))
    return f"Update {old} → {entry.latest_sha[:7]}{ready}"


# --------------------------------------------------------------------------- #
#  Network helpers
# --------------------------------------------------------------------------- #
_SSID_CACHE = {"t": 0.0, "v": None}


def _macos_ssid_profiler() -> Optional[str]:
    now = time.monotonic()
    if now - _SSID_CACHE["t"] < 30:
        return _SSID_CACHE["v"]
    ssid = None
    try:
        out = subprocess.run(["system_profiler", "SPAirPortDataType", "-json"],
                             capture_output=True, text=True, timeout=12).stdout
        data = json.loads(out)
        for iface in data.get("SPAirPortDataType", [{}])[0].get("spairport_airport_interfaces", []):
            cur = iface.get("spairport_current_network_information") or {}
            if cur.get("_name"):
                ssid = cur["_name"]
                break
    except Exception:
        pass
    _SSID_CACHE.update(t=now, v=ssid)
    return ssid


def current_ssid() -> Optional[str]:
    """Best-effort: return the SSID the machine is currently connected to."""
    system = platform.system()
    try:
        if system == "Windows":
            out = subprocess.run(["netsh", "wlan", "show", "interfaces"],
                                 capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                s = line.strip()
                if s.lower().startswith("ssid") and not s.lower().startswith("bssid"):
                    return s.split(":", 1)[1].strip() or None
        elif system == "Darwin":
            found = None
            for dev in ("en0", "en1"):
                out = subprocess.run(["ipconfig", "getsummary", dev],
                                     capture_output=True, text=True, timeout=5).stdout
                m = re.search(r"^\s*SSID\s*:\s*(.+)$", out, re.M)
                if m:
                    found = m.group(1).strip()
                    break
            if not found:
                out = subprocess.run(["networksetup", "-getairportnetwork", "en0"],
                                     capture_output=True, text=True, timeout=5).stdout
                m = re.search(r"Current Wi-Fi Network:\s*(.+)$", out, re.M)
                if m:
                    found = m.group(1).strip()
            if found and "redacted" not in found.lower():
                return found
            # macOS 14.4+ redacts the SSID from apps without Location Services permission;
            # system_profiler still reports it (slower, so the result is cached for 30 s).
            return _macos_ssid_profiler() or found
        else:
            out = subprocess.run(["iwgetid", "-r"], capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                return out
    except Exception:
        pass
    return None


def unit_reachable(host: Optional[str] = None, port: Optional[int] = None, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host or HOST, port or PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _resolve(host: str, port: int, timeout: float) -> Optional[str]:
    """getaddrinfo has no timeout of its own — on a LAN with no resolver (GARW) it can
    hang 10 s+. Run it in a helper thread and give up after `timeout`."""
    box: List[Optional[str]] = [None]

    def work():
        try:
            box[0] = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        except OSError:
            box[0] = None
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if not t.is_alive() else None


def internet_reachable(timeout: float = 3.0) -> bool:
    host, port = INTERNET_PROBE
    ip = _resolve(host, port, timeout)
    if not ip:
        return False
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def preflight(log, ssid: Optional[str] = None) -> bool:
    """Wi-Fi / reachability checks. Returns True if the unit is reachable."""
    if ssid is None:
        ssid = current_ssid()
    if ssid and "redacted" in ssid.lower():
        ssid = None
    if ssid is None:
        log("Wi-Fi name not available from the OS (macOS hides it without Location Services) — "
            "checking whether the unit answers instead.")
    elif ssid != TARGET_SSID:
        log(f"WARNING: connected to Wi-Fi '{ssid}', expected '{TARGET_SSID}'.")
    else:
        log(f"Wi-Fi: connected to '{ssid}'.")
    log(f"Checking {HOST}:{PORT} ...")
    if unit_reachable():
        log("GARW device is reachable.")
        return True
    log(f"GARW device not reachable at {HOST}:{PORT}. Join the '{TARGET_SSID}' network and try again.")
    return False


# --------------------------------------------------------------------------- #
#  The device: SSH session with upload / list / delete / reboot
# --------------------------------------------------------------------------- #
class UploadAborted(Exception):
    pass


class AuthFailed(RuntimeError):
    """Wrong SSH username/password for the unit."""


def _sq(s: str) -> str:
    """Single-quote for a POSIX shell."""
    return "'" + s.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# Bluetooth LE scan on this computer (bleak) — used to find the GPS's MAC.
# macOS hides peripheral MAC addresses from apps (CoreBluetooth hands out a per-Mac UUID), so there
# the scanner also connects to each GPS (laptimer.GPS_BLE_NAMES) and reads the Device Information "System ID" (0x2A23):
# Nordic-based devices (the supported GPS is one) derive it from the MAC as an EUI-64 — MAC with FF:FE in
# the middle — which gets the real address back. Windows and Linux report the MAC directly.
# ---------------------------------------------------------------------------
SYSTEM_ID_UUID = "00002a23-0000-1000-8000-00805f9b34fb"


def _is_gps(name: str) -> bool:
    """A Bluetooth name of a GPS the dash can use (laptimer.GPS_BLE_NAMES)."""
    if _lt:
        return _lt.is_gps_name(name)
    return "racebox" in (name or "").lower()


def _mac_from_system_id(raw: bytes) -> Optional[str]:
    if len(raw) != 8:
        return None
    b = raw[::-1]                      # little-endian on the wire → big-endian EUI-64
    if b[3:5] not in (b"\xff\xfe", b"\xfe\xff"):
        return None
    mac = b[:3] + b[5:]
    return ":".join(f"{x:02X}" for x in mac)


def _macos_bt_addresses() -> Dict[str, str]:
    """macOS: {device name: MAC} for every Bluetooth device the OS lists (connected or remembered), via
    system_profiler — the one place macOS does expose real addresses to a normal app."""
    if sys.platform != "darwin":
        return {}
    try:
        out = subprocess.run(["system_profiler", "-json", "SPBluetoothDataType"], capture_output=True, text=True, timeout=25).stdout
        data = json.loads(out or "{}")
    except Exception as e:
        FILE_LOG.debug("system_profiler failed: %s", e)
        return {}
    found: Dict[str, str] = {}
    mac_re = re.compile(r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")

    def walk(node, name=None):
        if isinstance(node, dict):
            addr = node.get("device_address") or node.get("device_addr")
            if name and isinstance(addr, str) and mac_re.match(addr.strip()):
                found[name] = addr.strip().upper().replace("-", ":")
            for k, v in node.items():
                walk(v, k if isinstance(v, dict) else name)
        elif isinstance(node, list):
            for v in node:
                walk(v, name)
    walk(data)
    return found


def ble_scan(seconds: float, log) -> List[Tuple[str, str, Optional[int], bool]]:
    """Scan with bleak. Returns [(address, name, rssi, address_is_real_mac)] sorted by signal.
    Raises RuntimeError with a human message when bleak is missing or the adapter is off."""
    try:
        import asyncio
        from bleak import BleakScanner, BleakClient
    except ImportError:
        raise RuntimeError("The 'bleak' package isn't installed, so GARW Genie can't scan for Bluetooth devices.\n\n"
                           "Run:  pip install bleak   (it's in requirements.txt) and start the app again.")

    def lookup_profiler(name: str) -> Optional[str]:
        table = _macos_bt_addresses()
        for k, v in table.items():
            if k.strip().lower() == name.lower() or name.lower() in k.lower():
                return v
        return None

    async def recover_mac(dev, name: str, adv) -> Optional[str]:
        """macOS only: get the real MAC of a GPS that CoreBluetooth shows as a UUID."""
        mfg = {k: bytes(v).hex() for k, v in (adv.manufacturer_data or {}).items()}
        svc = {k: bytes(v).hex() for k, v in (adv.service_data or {}).items()}
        log(f"  {name}: advertisement — manufacturer data {mfg or '{}'}, service data {svc or '{}'}, services {list(adv.service_uuids or [])}")
        mac = lookup_profiler(name)                      # remembered by macOS from an earlier connection?
        if mac:
            log(f"  {name}: macOS already knows this device — MAC {mac}")
            return mac
        try:
            log(f"  {name}: connecting to ask macOS for its address …")
            async with BleakClient(dev, timeout=15) as cl:
                mac = lookup_profiler(name)              # while connected, system_profiler lists it with the address
                if mac:
                    log(f"  {name}: MAC {mac} (from macOS while connected)")
                    return mac
                log(f"  {name}: macOS didn't list it while connected; reading Device Information …")
                for svc_ in cl.services:
                    if not svc_.uuid.lower().startswith("0000180a"):
                        continue
                    for ch in svc_.characteristics:
                        if "read" not in ch.properties:
                            continue
                        try:
                            raw = bytes(await cl.read_gatt_char(ch))
                        except Exception as e:
                            log(f"    {ch.description or ch.uuid}: unreadable ({e})")
                            continue
                        txt = raw.decode("ascii", "replace") if all(32 <= b < 127 for b in raw) else raw.hex()
                        log(f"    {ch.description or ch.uuid}: {txt}")
                        if ch.uuid.lower().startswith("00002a23"):
                            m = _mac_from_system_id(raw)
                            if m:
                                log(f"  {name}: MAC {m} (from System ID)")
                                return m
        except Exception as e:
            log(f"  {name}: couldn't connect ({e}).")
        return None

    async def run():
        # Callback scan rather than BleakScanner.discover(): discover() keeps only the LAST advertisement per
        # device, and a device's name usually travels in the scan response, not every packet — so a GPS
        # whose final packet happened to lack the name came back nameless. Here the name sticks once seen,
        # and the scan ends ~2 s after the first GPS shows up (or after `seconds` at most).
        seen: Dict[str, dict] = {}
        first_rb = {"t": None}
        loop = asyncio.get_running_loop()

        def on_adv(dev, adv):
            key = dev.address.upper()
            e = seen.setdefault(key, {"dev": dev, "adv": adv, "name": "", "rssi": None})
            e["dev"], e["adv"] = dev, adv
            nm = (adv.local_name or dev.name or "").strip()
            if nm and not (e["name"] and nm.replace("-", ":").upper() == key):
                e["name"] = nm                                    # sticky: a nameless packet never erases it
            if adv.rssi is not None:
                e["rssi"] = adv.rssi
            if _is_gps(e["name"]) and first_rb["t"] is None:
                first_rb["t"] = loop.time()

        log(f"Scanning for Bluetooth LE devices (up to {seconds:g} s) …")
        try:
            scanner = BleakScanner(detection_callback=on_adv)
            await scanner.start()
            t0 = loop.time()
            while loop.time() - t0 < seconds:
                if first_rb["t"] is not None and loop.time() - first_rb["t"] > 2.0:
                    break
                await asyncio.sleep(0.25)
            await scanner.stop()
        except Exception as e:   # adapter off / no permission / no adapter
            raise RuntimeError(f"Bluetooth scan failed: {e}\n\nIs Bluetooth switched on? "
                               + ("On macOS, also allow Bluetooth for GARW Genie in System Settings → Privacy & Security → Bluetooth."
                                  if sys.platform == "darwin" else ""))
        out = []
        for e in seen.values():
            dev, adv, name, rssi = e["dev"], e["adv"], e["name"], e["rssi"]
            addr = dev.address.upper()
            real = bool(_lt and _lt.MAC_RE.match(addr)) if _lt else bool(re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", addr))
            if not real and _is_gps(name):
                mac = await recover_mac(dev, name, adv)
                if mac:
                    addr, real = mac, True
            out.append((addr, name, rssi, real))
        out.sort(key=lambda t: (-(t[2] if t[2] is not None else -999), t[1].lower(), t[0]))
        n_rb = sum(_is_gps(n) for _, n, _, _ in out)
        log(f"Scan finished: {len(out)} device(s) seen, {n_rb} GPS.")
        if not n_rb:
            log("  No GPS advertising. It goes silent while anything is connected to it: a GARW that's switched on with "
                "this GPS's MAC set grabs it within seconds, as does the GPS's phone app. Switch the GARW off (or save "
                "'No GPS' to it) and close the phone app, then scan again.")
        return out
    return asyncio.run(run())


# ---------------------------------------------------------------------------
# USB stick preparation for the LapTimer dash: FAT32 + a top-level "laptimerdata" folder.
# Only removable / external disks are ever listed, and the GUI makes the user type ERASE.
# ---------------------------------------------------------------------------
USB_LABEL = "LAPTIMER"
USB_FOLDER = "laptimerdata"
#: the LapTimer writes its session logs (S####_….csv) into laptimerdata/sessions and keeps their …_summary.csv
#: (+ .bak) and …_sbest.txt in laptimerdata itself; older versions wrote the logs there too. Prepare makes both
#: folders; lap data is listed from both, and a download keeps that layout so Lap Analysis finds the summaries.
USB_SESSIONS = "sessions"


@dataclass
class UsbDisk:
    device: str          # /dev/disk4, \\.\PHYSICALDRIVE2, /dev/sdb
    name: str
    size: int            # bytes
    detail: str = ""     # bus / volumes, for the dialog

    @property
    def size_text(self) -> str:
        return f"{self.size / 1e9:.1f} GB" if self.size >= 1e9 else f"{self.size / 1e6:.0f} MB"


def usb_list_disks() -> List[UsbDisk]:
    """External / removable physical disks only — never the system disk."""
    disks: List[UsbDisk] = []
    if sys.platform == "darwin":
        import plistlib
        out = subprocess.run(["diskutil", "list", "-plist", "external", "physical"], capture_output=True, timeout=30).stdout
        for dev in plistlib.loads(out or b"<plist/>").get("WholeDisks", []):
            info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", dev], capture_output=True, timeout=30).stdout or b"<plist/>")
            if info.get("Internal") and not info.get("RemovableMediaOrExternalDevice"):
                continue
            disks.append(UsbDisk(f"/dev/{dev}", info.get("MediaName") or info.get("IORegistryEntryName") or dev,
                                 int(info.get("TotalSize") or info.get("Size") or 0),
                                 f"{info.get('BusProtocol', '')}  {'removable' if info.get('RemovableMedia') else 'external'}".strip()))
    elif sys.platform == "win32":
        ps = ("Get-CimInstance Win32_DiskDrive | Where-Object { $_.InterfaceType -eq 'USB' -or $_.MediaType -like '*Removable*' } | "
              "Select-Object DeviceID, Index, Model, Size, InterfaceType, MediaType | ConvertTo-Json -Compress")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True, timeout=60).stdout.strip()
        if out:
            items = json.loads(out)
            for it in (items if isinstance(items, list) else [items]):
                disks.append(UsbDisk(f"PHYSICALDRIVE{it['Index']}", str(it.get("Model") or "USB disk"), int(it.get("Size") or 0),
                                     f"{it.get('InterfaceType', '')}  {it.get('MediaType', '')}".strip()))
    else:
        out = subprocess.run(["lsblk", "-J", "-b", "-d", "-o", "NAME,SIZE,MODEL,TRAN,RM,TYPE,HOTPLUG"], capture_output=True, text=True, timeout=30).stdout
        for d in json.loads(out or "{}").get("blockdevices", []):
            if d.get("type") != "disk":
                continue
            if not (d.get("tran") == "usb" or d.get("rm") in (True, "1", 1) or d.get("hotplug") in (True, "1", 1)):
                continue
            disks.append(UsbDisk(f"/dev/{d['name']}", (d.get("model") or "USB disk").strip(), int(d.get("size") or 0),
                                 f"{d.get('tran') or ''}  {'removable' if d.get('rm') in (True, '1', 1) else ''}".strip()))
    return [d for d in disks if d.size > 0]


def usb_prepare(disk: UsbDisk, log, progress=None) -> str:
    """Erase the whole stick: MBR partition table, one FAT32 volume labelled LAPTIMER, then create the
    laptimerdata folder. Returns the mount point / drive. Raises RuntimeError with a readable message."""
    log(f"Erasing {disk.device} ({disk.name}, {disk.size_text}) → FAT32 '{USB_LABEL}' …")
    if sys.platform == "darwin":
        import plistlib
        r = subprocess.run(["diskutil", "eraseDisk", "FAT32", USB_LABEL, "MBRFormat", disk.device], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"diskutil could not format the stick:\n{(r.stderr or r.stdout).strip()}")
        log((r.stdout or "").strip().splitlines()[-1] if r.stdout.strip() else "Formatted.")
        mount = ""
        for _ in range(20):
            info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", disk.device + "s1"], capture_output=True, timeout=30).stdout or b"<plist/>")
            mount = info.get("MountPoint") or ""
            if mount:
                break
            time.sleep(0.5)
        if not mount:
            subprocess.run(["diskutil", "mount", disk.device + "s1"], capture_output=True, timeout=60)
            info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", disk.device + "s1"], capture_output=True, timeout=30).stdout or b"<plist/>")
            mount = info.get("MountPoint") or ""
        if not mount:
            raise RuntimeError("The stick was formatted but macOS didn't mount it — unplug it, plug it back in and create "
                               f"a folder called {USB_FOLDER} with a {USB_SESSIONS} folder inside it, by hand.")
    elif sys.platform == "win32":
        num = disk.device.replace("PHYSICALDRIVE", "")
        # FAT32 on Windows caps a volume at 32 GB, so bigger sticks get a 32 GB partition (the GARW doesn't need more).
        size_clause = "-Size 32GB" if disk.size > 32 * 1024 ** 3 else "-UseMaximumSize"
        logf = Path(tempfile.gettempdir()) / "garw_genie_usb.log"
        script = Path(tempfile.gettempdir()) / "garw_genie_usb.ps1"
        script.write_text(f"""$ErrorActionPreference = 'Stop'
try {{
  # Each step only when it's needed: Initialize-Disk refuses a disk that already has a partition style
  # ("The disk has already been initialized") and Clear-Disk refuses a blank (RAW) one. Many USB sticks
  # keep their MBR after Clear-Disk, so the style is checked again afterwards rather than assumed.
  $d = Get-Disk -Number {num}
  if ($d.IsOffline) {{ Set-Disk -Number {num} -IsOffline $false }}
  if ($d.IsReadOnly) {{ Set-Disk -Number {num} -IsReadOnly $false }}
  if ($d.PartitionStyle -ne 'RAW') {{
    Clear-Disk -Number {num} -RemoveData -RemoveOEM -Confirm:$false
  }}
  Get-Partition -DiskNumber {num} -ErrorAction SilentlyContinue | Remove-Partition -Confirm:$false -ErrorAction SilentlyContinue
  $d = Get-Disk -Number {num}
  if ($d.PartitionStyle -eq 'RAW') {{
    Initialize-Disk -Number {num} -PartitionStyle MBR
  }} elseif ($d.PartitionStyle -ne 'MBR') {{
    Set-Disk -Number {num} -PartitionStyle MBR
  }}
  $p = New-Partition -DiskNumber {num} {size_clause} -IsActive -AssignDriveLetter
  Format-Volume -Partition $p -FileSystem FAT32 -NewFileSystemLabel {USB_LABEL} -Confirm:$false | Out-Null
  Start-Sleep -Seconds 2
  $letter = (Get-Partition -DiskNumber {num} | Where-Object DriveLetter).DriveLetter | Select-Object -First 1
  New-Item -ItemType Directory -Path "$($letter):\\{USB_FOLDER}\\{USB_SESSIONS}" -Force | Out-Null
  "OK $($letter):" | Out-File -FilePath '{logf}' -Encoding ascii
}} catch {{
  "ERR $($_.Exception.Message)" | Out-File -FilePath '{logf}' -Encoding ascii
}}
""")
        if logf.exists():
            logf.unlink()
        log("Windows asks for administrator permission to format a disk — approve the prompt …")
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','\"{script}\"'"],
                       capture_output=True, text=True, timeout=900)
        result = logf.read_text().strip() if logf.exists() else ""
        if not result.startswith("OK"):
            raise RuntimeError("Formatting failed" + (f": {result[4:]}" if result.startswith("ERR") else
                               " — the administrator prompt was declined or didn't appear."))
        mount = result[3:].strip() + "\\"
    else:
        part = disk.device + ("p1" if disk.device[-1].isdigit() else "1")
        cmd = (f"umount {disk.device}* 2>/dev/null; parted -s {disk.device} mklabel msdos mkpart primary fat32 1MiB 100% set 1 boot on "
               f"&& partprobe {disk.device} && sleep 1 && mkfs.vfat -F 32 -n {USB_LABEL} {part}")
        r = subprocess.run(["pkexec", "sh", "-c", cmd], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"Formatting failed (needs parted + dosfstools and admin rights):\n{(r.stderr or r.stdout).strip()}")
        r = subprocess.run(["udisksctl", "mount", "-b", part], capture_output=True, text=True, timeout=60)
        m = re.search(r" at (\S+)", r.stdout or "")
        if not m:
            raise RuntimeError(f"Formatted, but couldn't mount {part} to create the folder — mount it and create {USB_FOLDER}/{USB_SESSIONS} by hand.")
        mount = m.group(1).rstrip(".")
    folder = Path(mount) / USB_FOLDER / USB_SESSIONS
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.is_dir():
        raise RuntimeError(f"Formatted, but the {USB_FOLDER}/{USB_SESSIONS} folder couldn't be created on {mount}.")
    usb_tidy(mount, log)
    usb_eject(disk, mount, log)
    log(f"Stick ready: FAT32 '{USB_LABEL}' with the {USB_FOLDER}/{USB_SESSIONS} folder.")
    return mount


def usb_tidy(mount: str, log) -> None:
    """Strip the junk the host OS drops on a freshly mounted FAT32 volume and stop it coming back:
    macOS .DS_Store / ._* / .Spotlight-V100 / .fseventsd / .Trashes / .TemporaryItems, Windows
    System Volume Information. Spotlight and fsevents are told to leave the stick alone."""
    m = Path(mount)
    removed = []
    if sys.platform == "darwin":
        subprocess.run(["mdutil", "-i", "off", mount], capture_output=True, timeout=60)        # no Spotlight index
        subprocess.run(["mdutil", "-E", mount], capture_output=True, timeout=60)               # erase any index already made
    for name in (".Spotlight-V100", ".fseventsd", ".Trashes", ".TemporaryItems", ".DS_Store", "System Volume Information", ".DocumentRevisions-V100"):
        pth = m / name
        if pth.is_dir() and not pth.is_symlink():
            shutil.rmtree(pth, ignore_errors=True)
            removed.append(name)
        elif pth.exists():
            try:
                pth.unlink()
                removed.append(name)
            except OSError:
                pass
    for pth in list(m.rglob("._*")) + list(m.rglob(".DS_Store")):
        try:
            pth.unlink()
            removed.append(pth.name)
        except OSError:
            pass
    if sys.platform == "darwin":
        # The standard "keep macOS off this stick" markers: an empty .metadata_never_index file stops Spotlight,
        # .fseventsd/no_log stops the fsevents journal, and a FILE called .Trashes keeps Finder from making the folder.
        try:
            (m / ".metadata_never_index").touch()
            (m / ".fseventsd").mkdir(exist_ok=True)
            (m / ".fseventsd" / "no_log").touch()
            (m / ".Trashes").touch()
        except OSError as e:
            log(f"  (couldn't write the macOS keep-off markers: {e})")
    if removed:
        log("  removed OS files: " + ", ".join(sorted(set(removed))))


def usb_eject(disk: UsbDisk, mount: str, log) -> None:
    """Flush and unmount so nothing else gets written (Finder/Explorer love to re-add their files)."""
    try:
        if sys.platform == "darwin":
            r = subprocess.run(["diskutil", "eject", disk.device], capture_output=True, text=True, timeout=120)
        elif sys.platform == "win32":
            letter = mount.rstrip("\\/")
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                f"(New-Object -ComObject Shell.Application).NameSpace(17).ParseName('{letter}').InvokeVerb('Eject')"],
                               capture_output=True, text=True, timeout=120)
        else:
            subprocess.run(["sync"], timeout=120)
            r = subprocess.run(["udisksctl", "unmount", "-b", disk.device + ("p1" if disk.device[-1].isdigit() else "1")],
                               capture_output=True, text=True, timeout=120)
            subprocess.run(["udisksctl", "power-off", "-b", disk.device], capture_output=True, timeout=120)
        if r.returncode == 0:
            log("  stick ejected — safe to unplug.")
        else:
            log(f"  (eject didn't work: {(r.stderr or r.stdout).strip()[:200]} — eject it yourself before unplugging)")
    except Exception as e:
        log(f"  (eject didn't work: {e} — eject it yourself before unplugging)")


class IC7Device:
    """One SSH session to the cluster. Callbacks keep it GUI-agnostic."""

    def __init__(self, log, confirm=None, progress=None,
                 host=None, port=None, username=None, password=None):
        self.log = log                                      # log(str)
        self._version_source: Optional[str] = None
        self.confirm = confirm or (lambda t, m: True)       # confirm(title, message) -> bool
        self.progress = progress or (lambda done, total: None)
        self.host, self.port = host or HOST, port or PORT
        self.username, self.password = username or USERNAME, password or PASSWORD
        self.client: Optional["paramiko.SSHClient"] = None

    # -- session -------------------------------------------------------------
    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        try:
            self.usb_unmount_temp()             # never leave the LapTimer's stick mounted behind
        except Exception:                       # noqa: BLE001
            pass
        self.close()

    def connect(self):
        if paramiko is None:
            raise RuntimeError("paramiko is not installed. Run:  pip install paramiko")
        self.log(f"Connecting to {self.username}@{self.host}:{self.port} ...")
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(self.host, port=self.port, username=self.username, password=self.password,
                           timeout=CONNECT_TIMEOUT, banner_timeout=CONNECT_TIMEOUT,
                           auth_timeout=CONNECT_TIMEOUT, look_for_keys=False, allow_agent=False)
        except paramiko.AuthenticationException:
            raise AuthFailed(f"SSH login failed for user '{self.username}' at {self.host} — "
                             "check the username and password in the header.")
        self.client = client
        FILE_LOG.info("SSH session opened to %s@%s:%s", self.username, self.host, self.port)
        self.log("Connected.")

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None

    def _run(self, cmd: str, timeout: float = 15) -> Tuple[int, str, str]:
        secret = getattr(self, "_fw_pass", None)
        shown = cmd.replace(secret, "*****") if secret and secret in cmd else cmd
        FILE_LOG.debug("SSH$ %s", shown if len(shown) < 600 else shown[:600] + " …")
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        rc = stdout.channel.recv_exit_status()
        if rc != 0 or err.strip():
            FILE_LOG.debug("   -> rc=%s%s", rc, ("  stderr: " + err.strip()[:300]) if err.strip() else "")
        return rc, out, err

    def _remote_exists(self, path: str) -> bool:
        rc, _, _ = self._run(f"test -e {_sq(path)}")
        return rc == 0

    # -- firmware gate -------------------------------------------------------
    def _read_version(self) -> Tuple[Optional[str], Optional[float]]:
        """(display, number). Firmware 5.5+ writes the version to /opt/IC7/version.txt; older v5
        units only have the float literal inside the binary, which is read as a fallback."""
        lo, hi = VERSION_SANE_RANGE
        rc, out, _ = self._run(f"cat {VERSION_FILE} 2>/dev/null")
        text = out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""
        if text:
            text = text.lstrip("vV").strip()
            m = re.match(r"(\d+(?:\.\d+)?)", text)
            number = float(m.group(1)) if m else None
            self._version_source = VERSION_FILE
            return text, number
        for offset in VERSION_OFFSETS:
            rc, out, _ = self._run(version_cmd(offset))
            raw = out.strip()
            if rc != 0 or not raw:
                continue
            try:
                value = float(raw.split()[0])
            except ValueError:
                continue
            if value == value and lo <= value <= hi:
                self._version_source = f"{BINARY_PATH} @{offset}"
                return f"{value:g}", value
        self._version_source = None
        return None, None

    def _read_version_number(self) -> Optional[float]:
        return self._read_version()[1]

    def detect_layout(self) -> str:
        """'v5' | 'v4' | 'both' | 'none' from the install directories."""
        has_v5 = self._remote_exists(BINARY_PATH)
        has_v4 = self._remote_exists(LEGACY_BINARY_PATH) or self._remote_exists(LEGACY_DIR)
        return "both" if (has_v5 and has_v4) else "v5" if has_v5 else "v4" if has_v4 else "none"

    def check_version(self) -> Optional[float]:
        """
            /opt/IC7/bin/IC7             -> v5 or newer   (OK)
            /opt/Garw_IC7/bin/Garw_IC7   -> v4            (refuse)
            both / neither               -> unexpected    (refuse)
        """
        self.log(f"Checking firmware layout: {BINARY_PATH} ...")
        layout = self.detect_layout()
        has_v5, has_v4 = layout in ("v5", "both"), layout in ("v4", "both")
        if not has_v5:
            if has_v4:
                raise RuntimeError(
                    f"This device is on v4 firmware ({LEGACY_DIR} present, {BINARY_PATH} missing).\n\n"
                    f"Dashes and dash settings need v{MIN_VERSION:g} or newer. Install the v4→v5 package from the "
                    "Firmware / System Info tab first — your settings files are carried across by the update.")
            raise RuntimeError(
                f"Neither {BINARY_PATH} nor {LEGACY_BINARY_PATH} found — is this a GARW device? Aborting.")
        if has_v4:
            raise RuntimeError(
                f"Both {BINARY_PATH} and {LEGACY_DIR} exist on this unit — that should never "
                "happen after an upgrade. Aborting; check the unit's firmware install.")
        display, version = self._read_version()
        if version is None:
            self.log(f"Firmware: v{MIN_VERSION:g}+ layout detected (no {VERSION_FILE}, and the version number "
                     f"is not readable from the binary at offsets {', '.join(map(str, VERSION_OFFSETS))}).")
        else:
            self.log(f"Firmware: v{display} ({self._version_source})")
            if version < MIN_VERSION:
                raise RuntimeError(
                    f"GARW device reports v{display}; v{MIN_VERSION:g} or newer is required. Aborting.")
        return version

    # -- inventory -----------------------------------------------------------
    def list_dashes(self) -> List[dict]:
        """
        [{name, has_qml, has_png, files, source: {…} or {}}] for every folder in
        the library. One shell round-trip; marker JSON travels base64-encoded.
        """
        script = (
            f"cd {_sq(LIBRARY_DIR)} 2>/dev/null || exit 0; "
            "for d in */; do d=${d%/}; [ -d \"$d\" ] || continue; "
            "q=0; p=0; [ -f \"$d/$d.qml\" ] && q=1; [ -f \"$d/$d.qml.png\" ] && p=1; "
            "n=$(find \"$d\" -type f | wc -l); "
            f"m=''; [ -f \"$d/{SOURCE_MARKER}\" ] && m=$(od -An -tx1 -v \"$d/{SOURCE_MARKER}\" | tr -d ' \\n'); "
            "echo \"$d|$q|$p|$n|$m\"; done; "
            # encrypted add-on dashes (e.g. LapTimer.enc) sit beside the folders and take a screen index like them
            "for f in *.enc; do [ -f \"$f\" ] || continue; n=${f%.enc}; "
            f"m=''; [ -f \".$n.enc{SOURCE_MARKER}\" ] && m=$(od -An -tx1 -v \".$n.enc{SOURCE_MARKER}\" | tr -d ' \\n'); "
            "echo \"$n|enc|enc|1|$m\"; done"
        )
        rc, out, err = self._run(script, timeout=60)
        dashes = []
        for line in out.splitlines():
            parts = line.rstrip("\n").split("|", 4)
            if len(parts) != 5 or parts[0].startswith("."):
                continue
            name, q, p, n, m = parts
            source = {}
            if m:
                try:
                    source = json.loads(bytes.fromhex(m).decode("utf-8"))
                except Exception:
                    source = {"error": "unreadable marker"}
            if q == "enc":
                dashes.append({"name": name, "has_qml": True, "has_png": False, "files": 1, "source": source, "enc": True})
                continue
            dashes.append({"name": name, "has_qml": q == "1", "has_png": p == "1",
                           "files": int(n.strip() or 0), "source": source, "enc": False})
        return dashes

    # -- upload --------------------------------------------------------------
    def confirm_replacements(self, pkgs: List[DashPackage]) -> None:
        rc, _, err = self._run(f"mkdir -p {_sq(LIBRARY_DIR)}")
        if rc != 0:
            raise RuntimeError(f"Cannot create {LIBRARY_DIR}: {err.strip()}")
        for p in pkgs:
            if p.enc and self._remote_exists(p.remote_dir):
                raise RuntimeError(f"There is already a dash folder called '{p.name}' in {LIBRARY_DIR} — the add-on "
                                   f"{p.name}.enc can't be installed next to it. Delete the '{p.name}' folder first "
                                   "if the add-on should replace it.")
        existing = [p.label for p in pkgs if self._remote_exists(p.remote_enc if p.enc else p.remote_dir)]
        if not existing:
            return
        plural = len(existing) > 1
        if not self.confirm(
            "Replace existing dash" + ("es?" if plural else "?"),
            ("These dashes already exist" if plural else "This dash already exists")
            + f" on the unit in {LIBRARY_DIR}:\n\n  " + "\n  ".join(existing)
            + "\n\nReplace " + ("them" if plural else "it") + "?"):
            raise UploadAborted("Upload cancelled — nothing was changed on the unit.")

    def upload(self, pkg: DashPackage, done_before: int = 0, grand_total: int = 0):
        remote_dir = pkg.remote_dir
        grand_total = grand_total or len(pkg.files)
        if self._remote_exists(remote_dir):
            self.log(f"Removing existing {remote_dir} ...")
            rc, _, err = self._run(f"rm -rf {_sq(remote_dir)}")
            if rc != 0:
                raise RuntimeError(f"Could not remove {remote_dir}: {err.strip()}")

        # Upload into a temp dir and rename into place so a dropped connection
        # never leaves a half-written dash in the library.
        tmp_dir = f"{LIBRARY_DIR}/.{pkg.name}.uploading"
        self._run(f"rm -rf {_sq(tmp_dir)}")
        sftp = self.client.open_sftp()
        try:
            made = set()

            def ensure_dir(path):
                if path in made:
                    return
                parent = path.rsplit("/", 1)[0]
                if parent and parent != LIBRARY_DIR and parent not in made:
                    ensure_dir(parent)
                try:
                    sftp.stat(path)
                except IOError:
                    sftp.mkdir(path)
                made.add(path)

            ensure_dir(tmp_dir)
            total = len(pkg.files)
            for i, (rel, data) in enumerate(pkg.files, 1):
                remote_path = f"{tmp_dir}/{rel}"
                if "/" in rel:
                    ensure_dir(remote_path.rsplit("/", 1)[0])
                self.log(f"  [{i}/{total}] {pkg.name}/{rel}  ({len(data):,} bytes)")
                FILE_LOG.debug("SFTP put %s (%d bytes)", remote_path, len(data))
                with sftp.file(remote_path, "wb") as fh:
                    fh.set_pipelined(True)
                    fh.write(data)
                self.progress(done_before + i, grand_total)
        finally:
            sftp.close()

        rc, _, err = self._run(
            f"mv {_sq(tmp_dir)} {_sq(remote_dir)} && chmod -R a+rX {_sq(remote_dir)} && sync")
        if rc != 0:
            self._run(f"rm -rf {_sq(tmp_dir)}")
            raise RuntimeError(f"Failed to finalise {remote_dir}: {err.strip()}")
        for fname in (f"{pkg.name}.qml", f"{pkg.name}.qml.png"):
            if not self._remote_exists(f"{remote_dir}/{fname}"):
                raise RuntimeError(f"Verification failed: {remote_dir}/{fname} missing after upload.")
        self.log(f"Uploaded {total} file(s) to {remote_dir}")

    def upload_enc(self, local_path: str) -> str:
        """Copy an encrypted add-on (Name.enc) into the library as-is: staged upload, size check, rename.
        Refused when a dash FOLDER of the same name exists (both would claim the same screen)."""
        fname = os.path.basename(local_path)
        name = fname[:-4]
        if not fname.lower().endswith(".enc") or not NAME_RE.match(name):
            raise RuntimeError(f"'{fname}' isn't a valid add-on file name (letters, digits, '-' and '_' only, ending in .enc).")
        remote = f"{LIBRARY_DIR}/{name}.enc"
        rc, out, _ = self._run(f"[ -d {_sq(LIBRARY_DIR + '/' + name)} ] && echo DIR; [ -e {_sq(remote)} ] && echo FILE; true")
        if "DIR" in out:
            raise RuntimeError(f"There is already a dash folder called '{name}' in {LIBRARY_DIR} — '{fname}' can't be installed "
                               f"next to it. Delete the '{name}' folder first if the add-on should replace it.")
        if "FILE" in out and not self.confirm("Replace add-on?", f"{remote} is already on the device. Replace it?"):
            raise UploadAborted("Install cancelled — nothing was changed on the unit.")
        size = os.path.getsize(local_path)
        tmp = f"{LIBRARY_DIR}/.{name}.enc.uploading"
        self.log(f"Uploading {fname} ({size:,} bytes) → {remote}")
        sftp = self.client.open_sftp()
        try:
            sftp.put(local_path, tmp, callback=lambda done, total: self.progress(done, total or 1))
        finally:
            sftp.close()
        rc, out, err = self._run(f"[ \"$(wc -c < {_sq(tmp)})\" -eq {size} ] && mv -f {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync && echo OK")
        if "OK" not in out:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Upload of {fname} failed: {err.strip() or 'size mismatch'}")
        self._run(f"rm -f {_sq(enc_marker_path(name))}")   # a manual copy isn't tracked to any GitHub commit
        self.log(f"Installed {remote}")
        self.clear_dash_cache()
        return name

    def upload_all(self, pkgs: List[DashPackage]):
        self.confirm_replacements(pkgs)
        grand_total = sum(len(p.files) for p in pkgs)
        done = 0
        for n, pkg in enumerate(pkgs, 1):
            self.log(f"--- Dash {n}/{len(pkgs)}: {pkg.label} ---")
            if pkg.enc:
                self.upload_enc_data(pkg.name, pkg.files[0][1], pkg.source)
            else:
                self.upload(pkg, done, grand_total)
            done += len(pkg.files)
            self.progress(done, grand_total)
        self.log(f"All {len(pkgs)} dash(es) uploaded: " + ", ".join(p.label for p in pkgs))
        self.clear_dash_cache()

    #: The IC7 binary's cached copies of the dashes (compiled QML and the like). Left in place, it can keep
    #: running the old version of a dash that was just installed or updated — cleared after every install.
    DASH_CACHE_DIRS = ("/root/.cache/IC7", "/.cache/IC7")

    def clear_dash_cache(self) -> None:
        rc, _, err = self._run("rm -rf " + " ".join(_sq(d) for d in self.DASH_CACHE_DIRS))
        if rc == 0:
            self.log("Cleared the dash cache (" + ", ".join(self.DASH_CACHE_DIRS) + ").")
        else:
            self.log(f"WARNING: couldn't clear the dash cache: {err.strip() or 'rm failed'}")

    def upload_enc_data(self, name: str, data: bytes, source: Optional[dict] = None) -> str:
        """Install Name.enc from bytes (staged upload, size check, rename) and record where it came from in a
        hidden marker beside it — or clear an old marker when there is no source (a manual install)."""
        remote = f"{LIBRARY_DIR}/{name}.enc"
        tmp = f"{LIBRARY_DIR}/.{name}.enc.uploading"
        self.log(f"Uploading {name}.enc ({len(data):,} bytes) → {remote}")
        sftp = self.client.open_sftp()
        try:
            sftp.putfo(io.BytesIO(data), tmp, file_size=len(data),
                       callback=lambda done, total: self.progress(done, total or 1))
        finally:
            sftp.close()
        rc, out, err = self._run(f"[ \"$(wc -c < {_sq(tmp)})\" -eq {len(data)} ] && mv -f {_sq(tmp)} {_sq(remote)} "
                                 f"&& chmod a+r {_sq(remote)} && sync && echo OK")
        if "OK" not in out:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Upload of {name}.enc failed: {err.strip() or 'size mismatch'}")
        marker = enc_marker_path(name)
        if source:
            self.write_text_file(marker, json.dumps(source, indent=2).encode("utf-8"), f"{name}.enc source marker")
        else:
            self._run(f"rm -f {_sq(marker)}")
        self.log(f"Installed {remote}")
        return name

    # -- delete --------------------------------------------------------------
    # -- lap timer ------------------------------------------------------------
    def require_laptimer(self, need_data_dir: bool = True) -> None:
        """The LapTimer dash is an optional add-on. Refuse clearly when its folder isn't on the device
        rather than creating files the (absent) dash would never read."""
        if not self._remote_exists(_lt.LAPTIMER_FILE):
            raise RuntimeError(
                f"The LapTimer dash isn't installed on this device ({_lt.LAPTIMER_FILE} not found).\n\n"
                "Install it first: Device Dashes → Install from .zip/.enc… → pick LapTimer.enc. Then make it an "
                "active screen (Active screens…), open it on the GARW once so it creates its data folder, and "
                "come back here.")
        if need_data_dir and not self._remote_exists(_lt.LAPTIMER_DATA_DIR):
            raise RuntimeError(
                f"The lap timer's data folder {_lt.LAPTIMER_DATA_DIR} isn't on the device yet.\n\n"
                "The LapTimer dash creates it the first time it runs — open the LapTimer screen on the GARW once "
                "(make it an active screen under Device Dashes → Active screens… if it isn't), then try again. "
                "(GARW Genie never creates it itself.)")

    def read_text_file(self, remote: str, max_bytes: int = 4 * 1024 * 1024) -> Optional[bytes]:
        sftp = self.client.open_sftp()
        try:
            with sftp.file(remote, "rb") as fh:
                data = fh.read(max_bytes)
            FILE_LOG.debug("SFTP get %s (%d bytes)", remote, len(data))
            return data
        except IOError:
            return None
        finally:
            sftp.close()

    def write_text_file(self, remote: str, data: bytes, what: str = "file") -> None:
        """Staged write (tmp + rename) with a size check. The folder must already exist (for the lap
        timer files that means the LapTimer dash is installed — see require_laptimer)."""
        folder = remote.rsplit("/", 1)[0]
        if not self._remote_exists(folder):
            raise RuntimeError(f"{folder} does not exist on the device.")
        tmp = remote + ".uploading"
        sftp = self.client.open_sftp()
        try:
            with sftp.file(tmp, "wb") as fh:
                fh.write(data)
        finally:
            sftp.close()
        rc, out, err = self._run(f"mv {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync && wc -c < {_sq(remote)}")
        if rc != 0 or out.strip() != str(len(data)):
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Failed to write {remote}: {err.strip() or 'size mismatch'}")
        FILE_LOG.debug("SFTP put %s (%d bytes)", remote, len(data))
        self.log(f"Wrote {what}: {remote} ({len(data):,} bytes)")

    def read_enabled_screens(self) -> Tuple[list, int, str]:
        """(active screens in slot order, total line count of the file, format). Blank lines are ignored.
        Index-format files give ints; name-format files (newer binaries) give the names as written."""
        rc, out, _ = self._run(f"cat {_sq(SCREEN_ENABLED_FILE)} 2>/dev/null")
        if rc != 0:
            return [], 0, SCREEN_FORMAT_INDEX
        return parse_enabled_screens(out)

    def write_enabled_screens(self, items: list, keep_lines: int = 0, fmt: str = SCREEN_FORMAT_INDEX) -> None:
        """Rewrite screen_enabled.txt in the unit's own format (indices or names), one per line, padded
        with blank lines to the file's previous length so its shape stays exactly as the firmware wrote it."""
        if not items or len(items) > MAX_ACTIVE_SCREENS:
            raise RuntimeError(f"Need 1–{MAX_ACTIVE_SCREENS} screens.")
        if fmt == SCREEN_FORMAT_NAME:
            if any(not isinstance(n, str) or not n.strip() or "\n" in n or "/" in n for n in items):
                raise RuntimeError("Screen names must be plain library names.")
            body = "\n".join(n.strip() for n in items) + "\n"
        else:
            if any(not isinstance(i, int) or i < 0 for i in items):
                raise RuntimeError(f"Need 1–{MAX_ACTIVE_SCREENS} screen indices.")
            body = "\n".join(str(i) for i in items) + "\n"
        indices = items
        extra = max(0, keep_lines - len(indices) - 1)
        body += "\n" * extra
        tmp = SCREEN_ENABLED_FILE + ".uploading"
        sftp = self.client.open_sftp()
        try:
            with sftp.file(tmp, "wb") as fh:
                fh.write(body.encode("utf-8"))
        finally:
            sftp.close()
        rc, _, err = self._run(f"mv {_sq(tmp)} {_sq(SCREEN_ENABLED_FILE)} && chmod a+r {_sq(SCREEN_ENABLED_FILE)} && sync")
        if rc != 0:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Failed to write {SCREEN_ENABLED_FILE}: {err.strip()}")
        FILE_LOG.debug("wrote %s: %s", SCREEN_ENABLED_FILE, indices)
        self.log(f"Active screens written: {', '.join(map(str, indices))} → {SCREEN_ENABLED_FILE}")

    #: where GARW Genie mounts the LapTimer's USB stick itself (read-only) when the dash hasn't
    USB_TEMP_MOUNT = "/tmp/garw_genie_usb"
    #: Lap data ids are '<src>:<rel>'. src 'dev' = the unit's /opt/IC7/laptimerdata; 'usb' = the stick's
    #: laptimerdata folder; 'usbroot' = the top of a stick that has no laptimerdata folder, where the dash
    #: writes laptimer_S0001_<track>_<stamp>.csv / _summary.csv / _sbest.txt instead (only those
    #: 'laptimer_' files are listed from there — the rest of the stick isn't lap data).
    USB_SRCS = ("usb", "usbroot")
    USB_ROOT_PREFIX = "laptimer_"

    @staticmethod
    def lapdata_split(i: str) -> Tuple[str, str]:
        src, _, rel = i.partition(":")
        return src, rel

    def lapdata_base(self, src: str) -> str:
        if src == "dev":
            return _lt.LAPTIMER_DATA_DIR
        mnt = getattr(self, "_usb_temp_root", None) or self.usb_locate()[0]
        if src == "usbroot":
            return mnt or ""
        if mnt and self._remote_exists(f"{mnt}/{USB_FOLDER}"):
            return f"{mnt}/{USB_FOLDER}"
        return _lt.LAPTIMER_USB_DIR          # older firmware: the stick's folder at /media/laptimerdata

    # -- the LapTimer's USB stick ----------------------------------------------
    def _usb_mounts(self) -> List[Tuple[str, str]]:
        """[(device, mount point)] for every USB disk (sd*) that is mounted, from /proc/mounts."""
        _, mounts, _ = self._run("cat /proc/mounts")
        out = []
        for ln in mounts.splitlines():
            f = ln.split()
            if len(f) >= 2 and re.match(r"^/dev/sd[a-z]+\d*$", f[0]):
                out.append((f[0], f[1].replace("\\040", " ")))
        return out

    def usb_locate(self) -> Tuple[Optional[str], str]:
        """(mount point, device) of the stick the dash is using, or (None, ''). The dash mounts it (at
        /media/usb0 on current firmware) only while its LapTimer screen shows. A mount of ours isn't it."""
        for dev_, mnt in self._usb_mounts():
            if mnt.startswith(self.USB_TEMP_MOUNT):
                continue
            return mnt, dev_
        return None, ""

    def usb_stick_state(self) -> Tuple[str, str]:
        """('mounted', '') when the dash has the stick mounted; ('unmounted', '/dev/sdXN') when a USB disk is
        plugged in but nothing has mounted it — the dash only mounts it while its LapTimer screen is showing;
        ('none', '') when there is no USB disk."""
        if self.usb_locate()[0] or self._remote_exists(_lt.LAPTIMER_USB_DIR):
            return "mounted", ""
        mounted_devs = {d for d, _m in self._usb_mounts()}
        # USB disks show up as sd*; the GARW's own storage is eMMC (mmcblk*), never listed here
        _, out, _ = self._run("for d in /sys/block/sd*; do [ -e \"$d\" ] || continue; n=${d##*/}; "
                              "echo \"$n $(ls -d $d/$n[0-9]* 2>/dev/null | sed 's#.*/##' | tr '\\n' ' ')\"; done")
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            disk, partitions = parts[0], parts[1:]
            if any(f"/dev/{x}" in mounted_devs for x in [disk] + partitions):
                continue                    # ours from an earlier job that didn't clean up — not the dash's
            return "unmounted", f"/dev/{partitions[0] if partitions else disk}"
        return "none", ""

    def usb_mount_temp(self, device: str) -> None:
        """Mount the stick read-only at a private folder, just for this listing / download. Read-only: nothing
        here can change what the dash wrote, and it is unmounted again as soon as the job is done."""
        m = self.USB_TEMP_MOUNT
        rc, _, err = self._run(f"mkdir -p {m} && (mount -t vfat -o ro {_sq(device)} {m} 2>/dev/null "
                               f"|| mount -o ro {_sq(device)} {m})", timeout=30)
        if rc != 0:
            raise RuntimeError(f"Couldn't mount the USB stick ({device}) read-only: {err.strip() or 'mount failed'}")
        self._usb_temp_mounted = True
        _, ls, _ = self._run(f"ls -1 {m} 2>/dev/null")
        top = [n.strip() for n in ls.splitlines()]
        if USB_FOLDER not in top and not any(n.startswith(self.USB_ROOT_PREFIX) for n in top):
            self.usb_unmount_temp()
            raise RuntimeError(f"The USB stick in the GARW has no LapTimer data — no '{USB_FOLDER}' folder and no "
                               f"{self.USB_ROOT_PREFIX}… files.")
        self._usb_temp_root = m
        self.log(f"USB stick {device} mounted read-only for this job.")

    def usb_unmount_temp(self) -> None:
        if getattr(self, "_usb_temp_mounted", False):
            self._run(f"sync; umount {self.USB_TEMP_MOUNT} && rmdir {self.USB_TEMP_MOUNT}", timeout=30)
            self._usb_temp_mounted = False
            self._usb_temp_root = None
            self.log("USB stick unmounted again.")

    def list_laptimer_data(self, temp_usb: bool = False) -> List[Tuple[str, int, float]]:
        """[(id, size, mtime)] for every lap-data file on the unit: id is 'dev:<rel>' for the internal
        folder (/opt/IC7/laptimerdata), 'usb:<rel>' for the stick's laptimerdata folder and 'usbroot:<name>'
        for laptimer_… files at the top of a stick without that folder (see USB_SRCS).

        Also sets self.lapdata_info: {'usb': 'mounted' | 'unmounted' | 'temp' | 'none', 'usb_device': …,
        'live': ids of files that grew or changed while we looked}. The GARW has no real-time clock, so its
        'now' and the files' modification times can't say what is being recorded; a file that changes over
        a couple of seconds is. With temp_usb, a stick the dash hasn't mounted is mounted read-only for the
        listing and unmounted again."""
        self.require_laptimer(need_data_dir=False)
        import stat as _stat
        usb, usb_dev = self.usb_stick_state()
        self.lapdata_info = {"usb": usb, "usb_device": usb_dev, "live": []}
        out: List[Tuple[str, int, float]] = []
        try:
            if usb == "unmounted" and temp_usb:
                self.usb_mount_temp(usb_dev)
                self.lapdata_info["usb"] = "temp"
            srcs = ["dev"]
            if self.lapdata_info["usb"] in ("mounted", "temp"):
                srcs += list(self.USB_SRCS)
            present = [src for src in srcs if self.lapdata_base(src) and self._remote_exists(self.lapdata_base(src))]
            if not present and self.lapdata_info["usb"] != "unmounted":
                raise RuntimeError(f"No lap data on the device: neither {_lt.LAPTIMER_DATA_DIR} nor a USB stick is there.")
            sftp = self.client.open_sftp()

            def walk(src: str, remote_dir: str, rel: str):
                for a in sftp.listdir_attr(remote_dir):
                    p = f"{remote_dir}/{a.filename}"
                    r = f"{rel}/{a.filename}" if rel else a.filename
                    if src == "usbroot":
                        # the top of the stick: only the dash's own laptimer_… files, no folders
                        if _stat.S_ISREG(a.st_mode or 0) and a.filename.startswith(self.USB_ROOT_PREFIX):
                            out.append((f"{src}:{r}", a.st_size or 0, float(a.st_mtime or 0)))
                    elif _stat.S_ISDIR(a.st_mode or 0):
                        walk(src, p, r)
                    elif _stat.S_ISREG(a.st_mode or 0):
                        out.append((f"{src}:{r}", a.st_size or 0, float(a.st_mtime or 0)))
            try:
                for src in present:
                    walk(src, self.lapdata_base(src), "")
                if out:
                    # look again a moment later: whatever grew or changed is being written right now
                    first = {i: (sz, mt) for i, sz, mt in out}
                    time.sleep(2.0)
                    del out[:]
                    for src in present:
                        walk(src, self.lapdata_base(src), "")
                    self.lapdata_info["live"] = [i for i, sz, mt in out if first.get(i, (sz, mt)) != (sz, mt)]
            finally:
                sftp.close()
        finally:
            self.usb_unmount_temp()
        out.sort(key=lambda t: (self.lapdata_split(t[0])[1].lower(), t[0]))
        return out

    # The LapTimer can't delete files: when it moves a session from the unit to the USB stick it empties the
    # old copy instead. Those 0-byte leftovers in /opt/IC7/laptimerdata are safe to remove.
    LAPDATA_EMPTY_JUNK = re.compile(r"^(sessions/)?(S\d{4,}|accel)_[^/]*(\.csv|_sbest\.txt|\.bak)$")   # S0007_…csv (+ _partN) / _summary.csv / _sbest.txt / .bak / accel_….csv

    #: Files LapTimer 3.24+ no longer writes (its session counter moved to sessionNo= in laptimer_config.txt,
    #: lap results into the logs, and it keeps no .bak copies). Offered for tidying up only when the dash on the
    #: unit is 3.24 or later — an older one still uses index.txt and the rest.
    LAPDATA_OBSOLETE = re.compile(r"^(index\.txt|probe\.txt|racebox_mac_address\.txt|[^/]*_summary\.csv\.bak|"
                                  r"best_[^/]*\.txt\.bak|coach_[^/]*\.bak|unit_logs[^/]*\.bak)$", re.I)

    def laptimer_uses_session_no(self) -> bool:
        """The LapTimer on the unit is 3.24+: its laptimer_config.txt carries the sessionNo= counter."""
        raw = self.read_text_file(f"{SCREEN_CONFIGS_DIR}/laptimer_config.txt") or b""
        return bool(re.search(rb"^\s*sessionNo\s*=", raw, re.M))

    def obsolete_laptimer_files(self, files: List[Tuple[str, int, float]], live=()) -> List[str]:
        """Ids of the files the dash no longer writes or reads (LAPDATA_OBSOLETE), in the unit's laptimerdata
        folder and on a mounted stick — [] unless the dash on the unit is 3.24+. The old Racebox MAC file is
        only listed once GPS_MAC_Address.txt is there beside it."""
        names = {(self.lapdata_split(i)[0], self.lapdata_split(i)[1].lower()) for i, _s, _m in files}
        cands = [i for i, _sz, _mt in files if i not in set(live) and self.lapdata_split(i)[0] != "usbroot"
                 and self.LAPDATA_OBSOLETE.match(self.lapdata_split(i)[1])
                 and (not self.lapdata_split(i)[1].lower().endswith("racebox_mac_address.txt")
                      or (self.lapdata_split(i)[0], "gps_mac_address.txt") in names)]
        if not cands or not self.laptimer_uses_session_no():
            return []
        return cands

    def remove_laptimer_files(self, ids: List[str]) -> List[str]:
        """Delete these lap-data files (ids from list_laptimer_data), skipping any a process has open. Returns
        the ids removed."""
        _, opened, _ = self._run("for p in /proc/[0-9]*/fd/*; do readlink \"$p\"; done 2>/dev/null || true")
        busy = {ln.strip() for ln in opened.splitlines() if ln.strip()}
        removed = []
        for i in ids:
            src, rel = self.lapdata_split(i)
            base = self.lapdata_base(src)
            if not base or src == "usbroot" or ".." in rel.split("/"):
                continue
            path = f"{base}/{rel}"
            if path in busy:
                continue
            rc, out, _ = self._run(f"[ -f {_sq(path)} ] && rm -f {_sq(path)} && echo gone")
            if rc == 0 and out.strip() == "gone":
                removed.append(i)
        if removed:
            self._run("sync")
            self.log(f"Removed {len(removed)} file(s) the LapTimer no longer uses: "
                     + ", ".join(self.lapdata_split(i)[1] for i in removed[:8]) + (" …" if len(removed) > 8 else ""))
        return removed

    def remove_empty_laptimer_files(self, files: List[Tuple[str, int, float]], live=()) -> List[str]:
        """Delete the 0-byte S####_….csv, …_summary.csv, …_sbest.txt and ….bak files in the unit's own laptimerdata folder
        and its sessions folder (no other subfolder, never the USB stick). Skipped: anything that changed while the list was read (`live`)
        and anything a process has open. Each file is checked again on the unit right before it goes, so one
        the dash started writing in the meantime stays. Returns the names removed."""
        base = _lt.LAPTIMER_DATA_DIR
        names = [i[4:] for i, sz, _mt in files
                 if i.startswith("dev:") and sz == 0 and i not in set(live) and self.LAPDATA_EMPTY_JUNK.match(i[4:])]
        if not names:
            return []
        _, opened, _ = self._run(f"for p in /proc/[0-9]*/fd/*; do readlink \"$p\"; done 2>/dev/null | grep -F {_sq(base + '/')} || true")
        busy = {ln.strip() for ln in opened.splitlines() if ln.strip()}
        removed = []
        for n in names:
            path = f"{base}/{n}"
            if path in busy:
                continue
            rc, out, _ = self._run(f"[ -f {_sq(path)} ] && [ ! -s {_sq(path)} ] && rm -f {_sq(path)} && echo gone")
            if rc == 0 and out.strip() == "gone":
                removed.append(n)
        if removed:
            self._run("sync")
            self.log(f"Removed {len(removed)} empty file(s) the LapTimer left in {base} after moving sessions to the "
                     "USB stick: " + ", ".join(removed[:8]) + (" …" if len(removed) > 8 else ""))
        return removed

    def download_laptimer_data(self, rels: List[str], dest_dir: str, delete_after: bool = False,
                               temp_usb: bool = False, never_delete=lambda rel: False) -> int:
        """Copy the chosen files out of laptimerdata into dest_dir (subfolders kept), verifying sizes.
        With delete_after, each file is removed from the device only after its copy verified.

        A file the lap timer is still writing (the current session) is copied as it stands when its download
        starts — the bytes up to that size — instead of failing because it grew meanwhile. Such a file is
        never deleted. With temp_usb the stick is mounted read-only for the job (so nothing on it can be
        deleted either) and unmounted afterwards."""
        live: List[str] = []
        if temp_usb:
            usb, dev_ = self.usb_stick_state()
            if usb == "unmounted":
                self.usb_mount_temp(dev_)
            elif usb == "none" and any(self.lapdata_split(i)[0] in self.USB_SRCS for i in rels):
                raise RuntimeError("The USB stick is no longer in the GARW.")
        sftp = self.client.open_sftp()
        done = 0
        try:
            sizes = {}
            # Files from both places: keep them apart in Device/ and USB/ so it's always clear which is which.
            # From one place only: straight into dest_dir.
            on_stick = lambda src: src in self.USB_SRCS
            both = len({on_stick(self.lapdata_split(i)[0]) for i in rels}) == 2
            bases = {src: self.lapdata_base(src) for src in {self.lapdata_split(i)[0] for i in rels}}
            for i in rels:
                src, r = self.lapdata_split(i)
                sizes[i] = sftp.stat(f"{bases[src]}/{r}").st_size or 0
            total = sum(sizes.values()) or 1
            got = 0
            for i in rels:
                src, r = self.lapdata_split(i)
                remote = f"{bases[src]}/{r}"
                local = Path(dest_dir) / (("USB" if on_stick(src) else "Device") if both else "") / Path(*r.split("/"))
                local.parent.mkdir(parents=True, exist_ok=True)
                tmp = local.with_name(local.name + ".part")
                before = sftp.stat(remote)
                want = before.st_size or 0              # the file as it is now; it may keep growing while we read
                with sftp.file(remote, "rb") as fh, open(tmp, "wb") as out:
                    fh.set_pipelined(True)
                    left = want
                    while left > 0:
                        chunk = fh.read(min(256 * 1024, left))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                        got += len(chunk)
                        self.progress(min(got, total), total)
                after = sftp.stat(remote)
                changed = (after.st_size or 0) != want or (after.st_mtime or 0) != (before.st_mtime or 0)
                if tmp.stat().st_size != want:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError(f"{r}: the file changed while it was being read (it got shorter) — "
                                       "stopped, nothing deleted on the device. Try again.")
                os.replace(tmp, local)
                FILE_LOG.debug("SFTP get %s (%d bytes%s) -> %s", remote, want, ", live" if changed else "", local)
                done += 1
                where = " [USB stick]" if on_stick(src) else ""
                if changed:
                    live.append(r)
                    self.log(f"  {r}{where}  ({want:,} bytes) — still being recorded: copied as it was when the "
                             "download started; download it again after the session for the rest")
                elif delete_after and never_delete(r):
                    self.log(f"  {r}{where}  ({want:,} bytes) — kept on the device (the dash's own file, not a session)")
                elif delete_after and not (on_stick(src) and getattr(self, "_usb_temp_root", None)):
                    sftp.remove(remote)
                    self.log(f"  {r}{where}  ({want:,} bytes) — downloaded and removed from the device")
                else:
                    self.log(f"  {r}{where}  ({want:,} bytes)")
        finally:
            sftp.close()
            self.usb_unmount_temp()
        self.lapdata_live = live
        return done

    def download_dashes_zip(self, names: List[str], zip_path: str) -> Tuple[int, int]:
        """Copy whole dash folders off the unit into a zip laid out exactly as 'Install from .zip'
        expects (<Name>/<Name>.qml, <Name>/<Name>.qml.png, assets …). Hidden files such as the
        GitHub marker are kept for reference; the uploader ignores them. Returns (dashes, files)."""
        bad = [n for n in names if not NAME_RE.match(n)]
        if bad:
            raise RuntimeError("Bad dash name(s): " + ", ".join(bad))
        sftp = self.client.open_sftp()
        import stat as _stat

        def walk(remote_dir: str):
            for a in sftp.listdir_attr(remote_dir):
                p = f"{remote_dir}/{a.filename}"
                if _stat.S_ISDIR(a.st_mode or 0):
                    yield from walk(p)
                elif _stat.S_ISREG(a.st_mode or 0):
                    yield p, a.st_size or 0
        total_files = 0
        try:
            files: List[Tuple[str, str, int]] = []   # (remote path, arcname, size)
            for n in names:
                base = f"{LIBRARY_DIR}/{n}"
                for rp, sz in walk(base):
                    files.append((rp, n + rp[len(base):], sz))
            if not files:
                raise RuntimeError("Nothing to download — the selected dash folders are empty.")
            total = sum(sz for _, _, sz in files) or 1
            done = 0
            tmp = zip_path + ".part"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for rp, arc, sz in files:
                    with sftp.file(rp, "rb") as fh:
                        data = fh.read()
                    zf.writestr(arc, data)
                    FILE_LOG.debug("SFTP get %s (%d bytes) -> zip:%s", rp, len(data), arc)
                    done += sz
                    total_files += 1
                    self.progress(done, total)
                self.log(f"  {total_files} file(s), {total / 1024:.0f} KB from {len(names)} dash(es)")
            os.replace(tmp, zip_path)
        finally:
            sftp.close()
        return len(names), total_files

    def delete_dashes(self, names: List[str]) -> List[str]:
        """rm -rf each named dash after one confirmation. Returns names removed."""
        names = [n for n in names if NAME_RE.match(n)]
        if not names:
            return []
        plural = len(names) > 1
        if not self.confirm(
            "Delete dash" + ("es?" if plural else "?"),
            f"Permanently delete from {LIBRARY_DIR} on the unit:\n\n  " + "\n  ".join(names)
            + "\n\nThis cannot be undone."):
            raise UploadAborted("Delete cancelled — nothing was changed on the unit.")
        removed = []
        for n in names:
            path = f"{LIBRARY_DIR}/{n}"
            extra = ""
            if not self._remote_exists(path) and self._remote_exists(path + ".enc"):
                path += ".enc"      # encrypted add-on (and its hidden GitHub source marker, if any)
                extra = f" {_sq(enc_marker_path(n))}"
            self.log(f"Deleting {path} ...")
            rc, _, err = self._run(f"rm -rf {_sq(path)}{extra} && sync")
            if rc != 0 or self._remote_exists(path):
                raise RuntimeError(f"Could not delete {path}: {err.strip() or 'still present'}")
            removed.append(n)
        self.log(f"Deleted {len(removed)} dash(es): {', '.join(removed)}")
        return removed

    # -- settings files (/opt/IC7/screen_configs) ----------------------------
    def config_usage(self) -> Dict[str, List[str]]:
        """{config filename: [dash names whose .qml mentions it]} from the installed library."""
        rc, out, _ = self._run(
            f"grep -o 'screen_configs/[A-Za-z0-9_.-]*' {LIBRARY_DIR}/*/*.qml 2>/dev/null", timeout=30)
        usage: Dict[str, List[str]] = {}
        for line in out.splitlines():
            # /opt/IC7/library/GTDash/GTDash.qml:screen_configs/gtdash_config.txt
            path, _, ref = line.partition(":screen_configs/")
            if not ref:
                continue
            ref = ref.strip().rstrip(".")   # prose in QML comments can end "…config.txt."
            if not ref:
                continue
            dash = path.rsplit("/", 2)[-2] if path.count("/") >= 2 else path
            usage.setdefault(ref, [])
            if dash not in usage[ref]:
                usage[ref].append(dash)
        return usage

    def list_configs(self) -> List[dict]:
        """[{name, size, mtime (epoch), dashes: [..]}] for every file in SCREEN_CONFIGS_DIR."""
        self._run(f"mkdir -p {_sq(SCREEN_CONFIGS_DIR)}")
        usage = self.config_usage()
        sftp = self.client.open_sftp()
        try:
            rows = []
            for a in sftp.listdir_attr(SCREEN_CONFIGS_DIR):
                if a.filename.startswith(".") or not (a.st_mode or 0) & 0o100000:  # regular files only
                    continue
                rows.append({"name": a.filename, "size": a.st_size or 0, "mtime": a.st_mtime or 0,
                             "dashes": usage.get(a.filename, [])})
        finally:
            sftp.close()
        # Files no readable dash claims may belong to an encrypted add-on (its QML can't be searched): match
        # them by name — LapTimer.enc ↔ laptimer_config.txt / LapTimer.cfg / LapTimer_settings.txt.
        rc, out, _ = self._run(f"cd {_sq(LIBRARY_DIR)} 2>/dev/null && ls -1 *.enc 2>/dev/null")
        encs = [ln[:-4] for ln in out.split() if ln.endswith(".enc")]
        for r in rows:
            r["enc"] = False
            if r["dashes"]:
                continue
            stem = r["name"].lower()
            hit = next((e for e in sorted(encs, key=len, reverse=True)
                        if stem == e.lower() or stem.startswith(e.lower() + "_") or stem.startswith(e.lower() + ".")
                        or stem.startswith(e.lower() + "-")), None)
            if hit:
                r["dashes"], r["enc"] = [hit], True
        # Configs a dash expects but that don't exist yet are worth showing too.
        present = {r["name"] for r in rows}
        present_stems = {os.path.splitext(n)[0].lower() for n in present}
        # A dash whose code names more than one settings file (an older name it still mentions, a .txt fallback
        # next to its .json — AgeSolo_config.txt / .json, Outrun.txt / Outrun_config.json) has its settings when
        # one of them is there. Only a dash with none of its files on the unit gets a "missing" row.
        has_file = {d for r in rows if r["size"] is not None for d in r["dashes"]}
        for ref, dashes in usage.items():
            if (ref not in present and os.path.splitext(ref)[0].lower() not in present_stems
                    and not any(d in has_file for d in dashes)):
                rows.append({"name": ref, "size": None, "mtime": None, "dashes": dashes, "enc": False})
        rows.sort(key=lambda r: r["name"].lower())
        return rows

    def read_dash_qml(self, dash: str) -> str:
        """The installed <dash>/<dash>.qml (for settings-file annotation)."""
        if not NAME_RE.match(dash):
            raise RuntimeError(f"Bad dash name: {dash}")
        sftp = self.client.open_sftp()
        try:
            with sftp.file(f"{LIBRARY_DIR}/{dash}/{dash}.qml", "rb") as fh:
                return fh.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        finally:
            sftp.close()

    def read_dash_png(self, dash: str) -> Optional[bytes]:
        """The installed <dash>/<dash>.qml.png preview image (None if missing)."""
        if not NAME_RE.match(dash):
            raise RuntimeError(f"Bad dash name: {dash}")
        sftp = self.client.open_sftp()
        try:
            with sftp.file(f"{LIBRARY_DIR}/{dash}/{dash}.qml.png", "rb") as fh:
                data = fh.read(8 * 1024 * 1024)
            FILE_LOG.debug("SFTP get %s/%s/%s.qml.png (%d bytes)", LIBRARY_DIR, dash, dash, len(data))
            return data
        except IOError:
            return None
        finally:
            sftp.close()

    def read_config(self, name: str) -> str:
        if "/" in name or name.startswith("."):
            raise RuntimeError(f"Bad config name: {name}")
        sftp = self.client.open_sftp()
        try:
            with sftp.file(f"{SCREEN_CONFIGS_DIR}/{name}", "rb") as fh:
                data = fh.read(CONFIG_PREVIEW_MAX + 1)
        finally:
            sftp.close()
        # the LapTimer's own files are one byte per character (ISO-8859-1), like all its files
        text = (_lt.decode_dash_text(data[:CONFIG_PREVIEW_MAX]) if (_lt and _is_laptimer_config(name))
                else data[:CONFIG_PREVIEW_MAX].decode("utf-8", errors="replace"))
        if len(data) > CONFIG_PREVIEW_MAX:
            text += "\n… (truncated)"
        return text

    def write_config(self, name: str, text: str) -> None:
        """Save edited text as SCREEN_CONFIGS_DIR/name (staged, then moved into place)."""
        if "/" in name or name.startswith(".") or not re.match(r"^[A-Za-z0-9_.\-]+$", name):
            raise RuntimeError(f"Bad config name: {name}")
        self._run(f"mkdir -p {_sq(SCREEN_CONFIGS_DIR)}")
        remote = f"{SCREEN_CONFIGS_DIR}/{name}"
        tmp = f"{SCREEN_CONFIGS_DIR}/.{name}.editing"
        lt_cfg = bool(_lt) and _is_laptimer_config(name)
        if lt_cfg:
            # The LapTimer's config follows the dash's own rules: every key kept (the text is saved as edited, so
            # keys this tool doesn't know — keyOffEject= and later ones — stay), the closing '#END' line kept,
            # the previous version kept as <name>.bak, and ISO-8859-1 text.
            old = self.read_text_file(remote) or b""
            had_end = any(ln.strip() == "#END" for ln in _lt.decode_dash_text(old).splitlines())
            # sessionNo= is the dash's session counter (it numbers S0001, S0002, … from it): a session driven
            # while this text was open has moved it on, and saving the older number would make the dash reuse
            # session numbers. Keep the device's when it's ahead (or when the edit dropped the line).
            pat = re.compile(r"^\s*sessionNo\s*=\s*(\d+)\s*$", re.M)
            m_dev = pat.search(_lt.decode_dash_text(old))
            m_new = pat.search(text)
            if m_dev and (not m_new or int(m_new.group(1)) < int(m_dev.group(1))):
                if m_new:
                    text = text[:m_new.start()] + f"sessionNo={m_dev.group(1)}" + text[m_new.end():]
                else:
                    lines = text.rstrip("\n").split("\n")
                    at = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip() == "#END"), len(lines))
                    lines.insert(at, f"sessionNo={m_dev.group(1)}")
                    text = "\n".join(lines) + "\n"
                self.log(f"  {name}: kept the dash's session counter sessionNo={m_dev.group(1)} "
                         f"(the edited text had {m_new.group(1) if m_new else 'none'}).")
            if had_end and not any(ln.strip() == "#END" for ln in text.splitlines()):
                text = text.rstrip("\n") + "\n#END\n"
                self.log(f"  {name}: the '#END' line was missing — put back at the end.")
            if old:
                rc, _, err = self._run(f"cp -p {_sq(remote)} {_sq(remote + '.bak')}")
                if rc == 0:
                    self.log(f"  previous version kept as {name}.bak")
        data = _lt.encode_dash_text(text) if lt_cfg else text.encode("utf-8")
        FILE_LOG.debug("SFTP put %s (%d bytes, staged as %s)", remote, len(data), tmp)
        sftp = self.client.open_sftp()
        try:
            with sftp.file(tmp, "wb") as fh:
                fh.write(data)
        finally:
            sftp.close()
        rc, _, err = self._run(f"mv {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync")
        if rc != 0:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Failed to save {remote}: {err.strip()}")
        self.log(f"Saved {remote}  ({len(data):,} bytes)")

    def delete_configs(self, names: List[str]) -> List[str]:
        """Delete settings files from SCREEN_CONFIGS_DIR after one confirmation. Returns names removed.
        A dash that is still installed simply writes a fresh file with its defaults next time it loads."""
        names = [n for n in names if n and "/" not in n and not n.startswith(".") and re.match(r"^[A-Za-z0-9_.\-]+$", n)]
        if not names:
            return []
        plural = len(names) > 1
        if not self.confirm("Delete settings file" + ("s?" if plural else "?"),
                            f"Permanently delete from {SCREEN_CONFIGS_DIR} on the unit:\n\n  " + "\n  ".join(names)
                            + "\n\nThe dash" + ("es" if plural else "") + " using " + ("them" if plural else "it")
                            + " will start again from default settings (or recreate the file with defaults).\n"
                              "Tip: 'Backup all to .zip…' first if you might want them back."):
            raise UploadAborted("Delete cancelled — nothing was changed on the unit.")
        removed = []
        for n in names:
            path = f"{SCREEN_CONFIGS_DIR}/{n}"
            self.log(f"Deleting {path} ...")
            rc, _, err = self._run(f"rm -f {_sq(path)} && sync")
            if rc != 0 or self._remote_exists(path):
                raise RuntimeError(f"Could not delete {path}: {err.strip() or 'still present'}")
            removed.append(n)
        self.log(f"Deleted {len(removed)} settings file(s): {', '.join(removed)}")
        return removed

    def download_configs(self, names: List[str], local_dir: str) -> List[str]:
        """Copy the named settings files into local_dir. Returns local paths."""
        os.makedirs(local_dir, exist_ok=True)
        saved = []
        sftp = self.client.open_sftp()
        try:
            for i, name in enumerate(names, 1):
                if "/" in name or name.startswith("."):
                    continue
                dest = os.path.join(local_dir, name)
                self.log(f"  [{i}/{len(names)}] {name} → {dest}")
                FILE_LOG.debug("SFTP get %s/%s -> %s", SCREEN_CONFIGS_DIR, name, dest)
                sftp.get(f"{SCREEN_CONFIGS_DIR}/{name}", dest)
                saved.append(dest)
                self.progress(i, len(names))
        finally:
            sftp.close()
        self.log(f"Downloaded {len(saved)} settings file(s) to {local_dir}")
        return saved

    def assets_dir(self) -> str:
        """Where the branding files live on this unit: /opt/IC7 (v5+) or /opt/Garw_IC7 (v4)."""
        cached = getattr(self, "_assets_dir", None)
        if cached:
            return cached
        layout = self.detect_layout()
        if layout == "none":
            raise RuntimeError(f"Neither {BINARY_PATH} nor {LEGACY_BINARY_PATH} found — is this a GARW device?")
        self._assets_dir = LEGACY_ASSETS_DIR if layout == "v4" else ASSETS_DIR
        return self._assets_dir

    def asset_status(self) -> Dict[str, Optional[dict]]:
        """{file name: {'size': int, 'dims': (w,h)|None} | None} for every DEVICE_ASSETS file."""
        out: Dict[str, Optional[dict]] = {}
        base = self.assets_dir()
        sftp = self.client.open_sftp()
        try:
            for _, _, fname, kind, _, _, _ in DEVICE_ASSETS:
                remote = f"{base}/{fname}"
                try:
                    st = sftp.stat(remote)
                except IOError:
                    out[fname] = None
                    continue
                dims, codec = None, None
                try:
                    with sftp.file(remote, "rb") as fh:
                        if kind == "png":
                            dims = png_size(fh.read(32))
                        else:
                            vi = mp4_info(fh.read(8 * 1024 * 1024))
                            codec = MP4_CODEC_NAMES.get(vi.get("codec"), vi.get("codec"))
                            if vi.get("width"):
                                dims = (vi["width"], vi["height"])
                except IOError:
                    pass
                out[fname] = {"size": st.st_size, "dims": dims, "codec": codec}
        finally:
            sftp.close()
        return out

    def read_asset(self, fname: str, max_bytes: int = 8 * 1024 * 1024) -> Optional[bytes]:
        if fname not in {a[2] for a in DEVICE_ASSETS}:
            raise RuntimeError(f"Not a device asset: {fname}")
        sftp = self.client.open_sftp()
        try:
            with sftp.file(f"{self.assets_dir()}/{fname}", "rb") as fh:
                return fh.read(max_bytes)
        except IOError:
            return None
        finally:
            sftp.close()

    def upload_asset(self, local_path: str, fname: str) -> str:
        """Copy a validated local file to <assets dir>/<fname> (staged, then renamed into place).
        Works on v4 and v5 units alike — the directory follows the firmware layout."""
        if fname not in {a[2] for a in DEVICE_ASSETS}:
            raise RuntimeError(f"Not a device asset: {fname}")
        base = self.assets_dir()
        remote = f"{base}/{fname}"
        tmp = f"{base}/.{fname}.uploading"
        if self._remote_exists(remote) and not self.confirm(
                "Replace file on the device?",
                f"{remote} already exists on the device.\n\nReplace it with\n{local_path}?"):
            raise UploadAborted(f"Upload cancelled — {remote} unchanged.")
        size = os.path.getsize(local_path)
        self.log(f"Uploading {local_path} → {remote}  ({size:,} bytes)")
        FILE_LOG.debug("SFTP put %s -> %s", local_path, remote)
        sftp = self.client.open_sftp()
        try:
            sftp.put(local_path, tmp, callback=lambda done, total: self.progress(done, total))
        finally:
            sftp.close()
        rc, out, err = self._run(f"mv {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync && wc -c < {_sq(remote)}")
        if rc != 0:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Failed to write {remote}: {err.strip()}")
        if out.strip() != str(size):
            raise RuntimeError(f"Size mismatch after upload ({out.strip()} vs {size} bytes) — try again.")
        self.log(f"Uploaded {fname} ({size:,} bytes, verified).")
        return remote

    # -- any file to any folder (Boot & Logo tab: "Upload a file") ---------------------------------
    #: never written to: kernel / device pseudo-filesystems
    NO_UPLOAD_DIRS = ("/proc", "/sys", "/dev", "/run")

    def list_remote_dirs(self, path: str) -> List[str]:
        """Names of the folders directly inside `path` on the unit, sorted (hidden ones left out)."""
        import stat as _stat
        sftp = self.client.open_sftp()
        try:
            return sorted((a.filename for a in sftp.listdir_attr(path)
                           if _stat.S_ISDIR(a.st_mode or 0) and not a.filename.startswith(".")), key=str.lower)
        finally:
            sftp.close()

    def upload_file_to(self, local_path: str, remote_dir: str, name: Optional[str] = None) -> str:
        """Copy one local file, unchanged, into remote_dir on the unit (staged as a hidden file, then renamed
        into place, size checked). Creates the folder after asking; asks before replacing a file."""
        name = name or os.path.basename(local_path)
        remote_dir = "/" + remote_dir.strip().strip("/") if remote_dir.strip() not in ("", "/") else "/"
        if "/" in name or name in ("", ".", "..") or "\0" in name:
            raise RuntimeError(f"Bad file name: {name!r}")
        if any(remote_dir == d or remote_dir.startswith(d + "/") for d in self.NO_UPLOAD_DIRS) or ".." in remote_dir.split("/"):
            raise RuntimeError(f"Uploading into {remote_dir} isn't allowed.")
        remote = f"{remote_dir.rstrip('/')}/{name}"
        tmp = f"{remote_dir.rstrip('/')}/.{name}.uploading"
        if not self._remote_exists(remote_dir):
            if not self.confirm("Create folder?", f"{remote_dir} doesn't exist on the device.\n\nCreate it and upload {name} there?"):
                raise UploadAborted("Upload cancelled — nothing was changed on the unit.")
            rc, _, err = self._run(f"mkdir -p {_sq(remote_dir)}")
            if rc != 0:
                raise RuntimeError(f"Couldn't create {remote_dir}: {err.strip()}")
        rc, out, _ = self._run(f"[ -d {_sq(remote)} ] && echo DIR; [ -f {_sq(remote)} ] && echo FILE; true")
        if "DIR" in out:
            raise RuntimeError(f"{remote} is a folder on the device — pick another name or folder.")
        if "FILE" in out and not self.confirm("Replace file on the device?",
                                              f"{remote} already exists on the device.\n\nReplace it with\n{local_path}?"):
            raise UploadAborted(f"Upload cancelled — {remote} unchanged.")
        size = os.path.getsize(local_path)
        self.log(f"Uploading {local_path} → {remote}  ({size:,} bytes)")
        FILE_LOG.debug("SFTP put %s -> %s", local_path, remote)
        sftp = self.client.open_sftp()
        try:
            sftp.put(local_path, tmp, callback=lambda done, total: self.progress(done, total or 1))
        finally:
            sftp.close()
        rc, out, err = self._run(f"mv {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync && wc -c < {_sq(remote)}")
        if rc != 0:
            self._run(f"rm -f {_sq(tmp)}")
            raise RuntimeError(f"Failed to write {remote}: {err.strip()}")
        if out.strip() != str(size):
            raise RuntimeError(f"Size mismatch after upload ({out.strip()} vs {size} bytes) — try again.")
        self.log(f"Uploaded {name} ({size:,} bytes, verified) to {remote_dir}.")
        return remote

    def upload_configs(self, local_paths: List[str]) -> List[str]:
        """Copy local files into SCREEN_CONFIGS_DIR (asks once before overwriting)."""
        local_paths = [p for p in local_paths if os.path.isfile(p)]
        if not local_paths:
            return []
        self._run(f"mkdir -p {_sq(SCREEN_CONFIGS_DIR)}")
        names = [os.path.basename(p) for p in local_paths]
        bad = [n for n in names if not re.match(r"^[A-Za-z0-9_.\-]+$", n)]
        if bad:
            raise RuntimeError("Unsafe file name(s): " + ", ".join(bad))
        existing = [n for n in names if self._remote_exists(f"{SCREEN_CONFIGS_DIR}/{n}")]
        if existing and not self.confirm(
                "Overwrite settings file" + ("s?" if len(existing) > 1 else "?"),
                f"Already on the unit in {SCREEN_CONFIGS_DIR}:\n\n  " + "\n  ".join(existing)
                + "\n\nOverwrite with your local copy?"):
            raise UploadAborted("Upload cancelled — settings on the unit unchanged.")
        sent = []
        sftp = self.client.open_sftp()
        try:
            for i, (path, name) in enumerate(zip(local_paths, names), 1):
                remote = f"{SCREEN_CONFIGS_DIR}/{name}"
                tmp = f"{SCREEN_CONFIGS_DIR}/.{name}.uploading"
                self.log(f"  [{i}/{len(names)}] {path} → {remote}  ({os.path.getsize(path):,} bytes)")
                FILE_LOG.debug("SFTP put %s -> %s", path, remote)
                sftp.put(path, tmp)
                rc, _, err = self._run(f"mv {_sq(tmp)} {_sq(remote)} && chmod a+r {_sq(remote)} && sync")
                if rc != 0:
                    self._run(f"rm -f {_sq(tmp)}")
                    raise RuntimeError(f"Failed to write {remote}: {err.strip()}")
                sent.append(name)
                self.progress(i, len(names))
        finally:
            sftp.close()
        self.log(f"Uploaded {len(sent)} settings file(s): {', '.join(sent)}")
        return sent

    # -- system information ----------------------------------------------------
    def system_info(self) -> List[Tuple[str, str]]:
        """Ordered (label, value) pairs describing the unit. Tolerant of missing tools."""
        script = r"""
echo "@@layout_v5=$([ -e /opt/IC7/bin/IC7 ] && echo 1 || echo 0)"
echo "@@layout_v4=$([ -e /opt/Garw_IC7 ] && echo 1 || echo 0)"
echo "@@bootloader=$(cat /opt/IC7/bootloader_version.txt 2>/dev/null | tr -d '\r\n')"
echo "@@hostname=$(hostname 2>/dev/null)"
echo "@@kernel=$(uname -r 2>/dev/null)"
echo "@@arch=$(uname -m 2>/dev/null)"
echo "@@uname=$(uname -a 2>/dev/null)"
echo "@@os=$( (grep -s PRETTY_NAME /etc/os-release || grep -s NAME= /etc/os-release || cat /etc/issue 2>/dev/null) | head -1 | sed 's/^[A-Z_]*=//; s/\"//g')"
echo "@@cpu_model=$( (grep -m1 -E '^(model name|Processor|Hardware)' /proc/cpuinfo) | cut -d: -f2- | sed 's/^ *//')"
echo "@@cpu_hw=$(grep -m1 '^Hardware' /proc/cpuinfo | cut -d: -f2- | sed 's/^ *//')"
echo "@@cpu_cores=$(grep -c '^processor' /proc/cpuinfo)"
echo "@@cpu_mhz=$(grep -m1 -i 'MHz' /proc/cpuinfo | cut -d: -f2- | sed 's/^ *//')"
echo "@@cpu_freq=$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq 2>/dev/null)"
echo "@@cpu_temp=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null)"
echo "@@mem_total=$(grep MemTotal /proc/meminfo | awk '{print $2}')"
echo "@@mem_avail=$(grep -E 'MemAvailable' /proc/meminfo | awk '{print $2}')"
echo "@@mem_free=$(grep -E '^MemFree' /proc/meminfo | awk '{print $2}')"
echo "@@uptime=$(cut -d. -f1 /proc/uptime)"
echo "@@load=$(cut -d' ' -f1-3 /proc/loadavg)"
echo "@@date=$(date 2>/dev/null)"
echo "@@disk_root=$(df -k / 2>/dev/null | tail -1)"
echo "@@disk_opt=$(df -k /opt 2>/dev/null | tail -1)"
echo "@@disk_mnt=$(df -k /mnt 2>/dev/null | tail -1)"
echo "@@ip=$( (ip -4 addr show 2>/dev/null || ifconfig 2>/dev/null) | grep -o 'inet [0-9.]*' | grep -v 127.0.0.1 | awk '{print $2}' | tr '\n' ' ')"
echo "@@mac=$( (cat /sys/class/net/wlan0/address || cat /sys/class/net/eth0/address) 2>/dev/null)"
echo "@@ic7_running=$( (pidof IC7 || pgrep -x IC7) 2>/dev/null | wc -w)"
echo "@@v4_running=$( (pidof Garw_IC7 || pgrep -x Garw_IC7) 2>/dev/null | wc -w)"
echo "@@ccrypt=$(which ccrypt 2>/dev/null)"
echo "@@dashes=$(ls -1 /opt/IC7/library 2>/dev/null | grep -v '^\.' | wc -l)"
B=/opt/IC7/bin/IC7; [ -e "$B" ] || B=/opt/Garw_IC7/bin/Garw_IC7
echo "@@qt_linked=$( (LD_TRACE_LOADED_OBJECTS=1 "$B" 2>/dev/null || ldd "$B" 2>/dev/null) | grep -m1 -o '/[^ ]*libQt5Core[^ ]*')"
echo "@@qt_files=$(ls /usr/lib/libQt5Core.so.5.*.* /usr/lib/arm-linux-gnueabihf/libQt5Core.so.5.*.* /build/qt512/output/host/usr/arm-buildroot-linux-gnueabihf/sysroot/usr/lib/libQt5Core.so.5.*.* 2>/dev/null | tr '\n' ' ')"
echo "@@qml_dir=$( (ls -d /usr/qml /usr/lib/qt/qml /build/qt512/output/host/usr/arm-buildroot-linux-gnueabihf/sysroot/usr/qml 2>/dev/null) | tr '\n' ' ')"
echo "@@ic7_bin=$(ls -l /opt/IC7/bin/IC7 2>/dev/null | awk '{print $5}')"
echo "@@v4_bin=$(ls -l /opt/Garw_IC7/bin/Garw_IC7 2>/dev/null | awk '{print $5}')"
"""
        rc, out, _ = self._run(script, timeout=40)
        raw = {}
        for line in out.splitlines():
            if line.startswith("@@") and "=" in line:
                k, _, v = line[2:].partition("=")
                raw[k] = v.strip()
        vdisplay, version = self._read_version() if raw.get("layout_v5") == "1" else (None, None)

        def kb(v):
            try:
                n = int(v)
            except ValueError:
                return v
            return f"{n / 1024:.0f} MB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.2f} GB"

        def df(v):
            parts = v.split()
            if len(parts) < 5:
                return v or "—"
            try:
                total, used = int(parts[1]), int(parts[2])
                return f"{kb(str(used))} used of {kb(str(total))} ({parts[4]})"
            except ValueError:
                return v

        def uptime(v):
            try:
                secs = int(v)
            except ValueError:
                return v
            d, r = divmod(secs, 86400)
            h, r = divmod(r, 3600)
            m = r // 60
            return (f"{d}d " if d else "") + f"{h}h {m:02d}m"

        layout = {"11": "v5 + legacy v4 dir (unexpected)", "10": "v5", "01": "v4", "00": "not a GARW device?"}[
            raw.get("layout_v5", "0") + raw.get("layout_v4", "0")]
        temp = raw.get("cpu_temp", "")
        if temp.isdigit():
            temp = f"{int(temp) / (1000 if int(temp) > 1000 else 1):.0f} °C"
        freq = raw.get("cpu_freq", "")
        if freq.isdigit():
            freq = f"{int(freq) / 1000:.0f} MHz"
        # Qt: prefer the library the binary really loads; resolve symlink -> real versioned file.
        qt_path = raw.get("qt_linked", "")
        qt_files = raw.get("qt_files", "").split()
        if qt_path:
            rc, real, _ = self._run(f"readlink -f {_sq(qt_path)} 2>/dev/null || echo {_sq(qt_path)}")
            qt_path = real.strip() or qt_path
        elif qt_files:
            qt_path = qt_files[0]
        qt_ver = re.search(r"libQt5Core\.so\.(\d+\.\d+\.\d+)", qt_path or "")
        qt_str = (f"{qt_ver.group(1)}  ·  {qt_path}" if qt_ver else (qt_path or "—"))
        if qt_files and qt_path and any(f != qt_path for f in qt_files):
            others = [f for f in qt_files if f != qt_path]
            qt_str += f"   (+{len(others)} other cop{'y' if len(others) == 1 else 'ies'})"
        cpu = raw.get("cpu_model") or raw.get("cpu_hw") or "—"
        if raw.get("cpu_hw") and raw.get("cpu_hw") != cpu:
            cpu += f"  ({raw['cpu_hw']})"
        info = [
            ("Firmware", (f"v{vdisplay}  ({self._version_source})" if vdisplay else "v5+ (number unreadable)")
                         if raw.get("layout_v5") == "1" else layout),
            ("Install layout", layout),
            ("Bootloader", raw.get("bootloader") or "—"),
            ("GARW binary process", "running" if any(raw.get(k, "0") not in ("", "0") for k in ("ic7_running", "v4_running"))
                                    else "not running"),
            ("Dashes in library", (raw.get("dashes") or "0") if raw.get("layout_v5") == "1"
                                  else "— (the dash library needs v5 firmware)"),
            ("OS", raw.get("os") or "—"),
            ("Kernel", f"{raw.get('kernel', '—')} ({raw.get('arch', '')})".strip()),
            ("Qt", qt_str),
            ("QML imports", raw.get("qml_dir", "").strip() or "—"),
            # the binary this unit actually has: v5's /opt/IC7/bin/IC7, or v4's /opt/Garw_IC7/bin/Garw_IC7
            ("GARW binary", f"{BINARY_PATH}  ({int(raw['ic7_bin']):,} bytes)" if raw.get("ic7_bin", "").isdigit()
                            else f"{LEGACY_BINARY_PATH}  ({int(raw['v4_bin']):,} bytes)" if raw.get("v4_bin", "").isdigit()
                            else "not found"),
            ("CPU", cpu),
            ("Cores / clock", f"{raw.get('cpu_cores', '?')} × {freq or raw.get('cpu_mhz') or '?'}"
                              + (f"  ·  {temp}" if temp else "")),
            ("RAM", f"{kb(raw['mem_total'])} total, {kb(raw.get('mem_avail') or raw.get('mem_free', '0'))} available"
                    if raw.get("mem_total") else "—"),
            ("Storage /", df(raw.get("disk_root", ""))),
            ("Storage /opt", df(raw.get("disk_opt", "")) if raw.get("disk_opt") != raw.get("disk_root") else "(same as /)"),
            ("Scratch /mnt", df(raw.get("disk_mnt", ""))),
            ("Uptime / load", f"{uptime(raw.get('uptime', ''))}   load {raw.get('load', '—')}"),
            ("Device clock", raw.get("date") or "—"),
            ("Hostname", raw.get("hostname") or "—"),
            ("IP / MAC", f"{raw.get('ip', '').strip() or '—'}   {raw.get('mac', '')}".rstrip()),
            ("ccrypt on unit", raw.get("ccrypt") or "not found"),
        ]
        return info

    # -- firmware ------------------------------------------------------------
    def read_firmware_passphrase(self, layout: str) -> str:
        """The passphrase the unit's own updater uses, read from the GARW binary on the device
        (`… K99updater start <passphrase> <ver>`). BusyBox has no `strings`, so `grep -a -o`."""
        binaries = [BINARY_PATH, LEGACY_BINARY_PATH] if layout in ("v5", "both") else [LEGACY_BINARY_PATH, BINARY_PATH]
        for b in binaries:
            if not self._remote_exists(b):
                continue
            rc, out, _ = self._run(f"grep -a -o {_sq(UPDATER_MARKER + '[^ ]*')} {_sq(b)} | head -1", timeout=60)
            m = re.search(re.escape(UPDATER_MARKER) + r"(\S+)", out)
            if rc == 0 and m:
                self._fw_pass = m.group(1)
                self.log(f"Update passphrase read from {b} (masked in logs).")
                return self._fw_pass
        raise RuntimeError("Could not find the updater passphrase in the GARW binary on the unit "
                           f"(looked for '{UPDATER_MARKER.strip()}' in {', '.join(binaries)}). "
                           "This firmware may use a different update mechanism — aborting before touching anything.")

    @staticmethod
    def _local_ccrypt() -> Optional[str]:
        import shutil
        return shutil.which("ccrypt")

    # -- firmware through the dash's own updater (firmware 5.97+) -------------
    def web_update_status(self, timeout: float = 4) -> Optional[dict]:
        """The dash app's update state from GET /update, e.g. {"enabled": true, "parked": true,
        "state": "idle", "progress": 0, "message": ""}. None when the unit doesn't answer it
        (firmware before 5.97 has no web updater; 5.5 has no web server at all)."""
        try:
            conn = http.client.HTTPConnection(self.host, WEB_UPDATE_PORT, timeout=timeout)
            try:
                conn.request("GET", WEB_UPDATE_PATH)
                resp = conn.getresponse()
                body = resp.read()
            finally:
                conn.close()
        except (OSError, http.client.HTTPException):
            return None
        if resp.status != 200:
            return None
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            return None
        return data if isinstance(data, dict) and "state" in data else None

    def _wait_for_unit(self, timeout: float) -> bool:
        """After the dash reboots itself: wait for SSH to answer again and reconnect."""
        deadline = time.time() + timeout
        time.sleep(10)                          # the unit takes a while to go down
        while time.time() < deadline:
            try:
                socket.create_connection((self.host, self.port), timeout=3).close()
            except OSError:
                time.sleep(3)
                continue
            try:
                self.connect()
                return True
            except Exception:                   # noqa: BLE001  (sshd up before the login works)
                time.sleep(3)
        return False

    def install_firmware_web(self, archive_path: str, status: dict, on_step=lambda step: None) -> dict:
        """
        Firmware 5.97+: hand the package to the dash app's own updater, the same path as the
        phone's UPDATE panel. The dash shows its update banner, takes one update at a time,
        refuses while the car is moving or when /opt/IC7/webupdate_off exists, decrypts with its
        own key, runs the package's run script and then reboots the unit by itself.
          1. POST the zip to http://<unit>/update?name=<file name>
          2. poll GET /update until "done" (or "failed" with the dash's reason)
          3. wait for the unit to come back, reconnect SSH and read the new version
        The unit has already rebooted: result['rebooted'] is True, so the caller must not reboot it.
        """
        name = os.path.basename(archive_path)
        size = os.path.getsize(archive_path)
        if not status.get("enabled", True):
            raise RuntimeError("Updates over Wi-Fi are switched off on this unit (/opt/IC7/webupdate_off). "
                               "Use a USB drive, or remove that file first.")
        if not status.get("parked", True):
            raise RuntimeError("The dash says the car is moving. Stop the car before updating.")
        if status.get("state") in ("receiving", "installing", "done"):
            raise RuntimeError("The dash is already busy with an update: " + (status.get("message") or status["state"]))

        before = self.detect_layout()
        display_before, _ = self._read_version()
        self.log(f"Firmware package: {name}  ({size / 1024 / 1024:.1f} MB)")
        self.log(f"Unit runs v{display_before or '?'} with the built-in web updater: "
                 "the dash installs the package itself (no SSH unpacking).")
        FILE_LOG.info("HTTP POST firmware %s -> http://%s%s (%d bytes)", archive_path, self.host, WEB_UPDATE_PATH, size)

        # -- 1. upload ---------------------------------------------------------
        on_step("upload")
        self.log(f"Uploading {name} to http://{self.host}{WEB_UPDATE_PATH} ...")
        query = urllib.parse.urlencode({"name": name})
        conn = http.client.HTTPConnection(self.host, WEB_UPDATE_PORT, timeout=60)
        sent = 0
        try:
            conn.putrequest("POST", f"{WEB_UPDATE_PATH}?{query}")
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(size))
            conn.endheaders()
            sent = 0
            with open(archive_path, "rb") as fh:
                while True:
                    chunk = fh.read(64 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
                    sent += len(chunk)
                    self.progress(sent, size)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            status_code = resp.status
        except (OSError, http.client.HTTPException) as e:
            # A refusal closes the connection while we're still sending; the dash keeps the reason.
            # But once every byte has gone out, a reply that times out or a dropped connection doesn't mean
            # it was refused — the dash may already be checking or installing it. Ask before saying so.
            now = self.web_update_status() or {}
            if sent >= size and now.get("state") in ("receiving", "installing", "done"):
                self.log(f"  (no reply to the upload — {e} — but the dash reports '{now.get('state')}': carrying on)")
                body, status_code = json.dumps(now), 200
            else:
                reason = now.get("message") or str(e)
                raise RuntimeError(f"The dash didn't take the update: {reason.rstrip('.')}. Nothing was installed.")
        finally:
            conn.close()
        try:
            reply = json.loads(body)
        except ValueError:
            reply = {}
        if not isinstance(reply, dict):
            reply = {}
        if status_code != 200:
            reason = str(reply.get("error") or body.strip() or status_code)
            raise RuntimeError(f"The dash refused the update: {reason.rstrip('.')}. Nothing was installed.")
        self.log("Upload complete. " + (reply.get("message") or ""))

        # -- 2. dash installs --------------------------------------------------
        on_step("install")
        self.log("The dash is installing the update — do not power off the unit ...")
        deadline = time.time() + WEB_UPDATE_INSTALL_TIMEOUT
        state, last_message = reply.get("state"), None
        seen_installing = state == "installing"
        silent_since = None
        while time.time() < deadline:
            current = self.web_update_status()
            if current is None:
                if seen_installing or state == "done":
                    break                       # it rebooted before we saw "done"
                # The upload was accepted, so a dash that stops answering is going down to reboot (a small
                # package can install between two polls). 45 s of silence = rebooting; the version check after
                # the reconnect tells whether the update took.
                silent_since = silent_since or time.time()
                if time.time() - silent_since > 45:
                    self.log("  the dash stopped answering — rebooting")
                    break
                time.sleep(2)
                continue
            silent_since = None
            state = current.get("state")
            message = current.get("message") or ""
            if message and message != last_message:
                self.log(f"  dash: {message}")
                last_message = message
            if state == "failed":
                raise RuntimeError(f"The dash's updater failed: {message}")
            if state == "installing":
                seen_installing = True
            if state == "done":
                break
            if state == "idle" and seen_installing:
                break                           # new app already up
            time.sleep(1)
        else:
            raise RuntimeError("The dash was still installing after "
                               f"{WEB_UPDATE_INSTALL_TIMEOUT // 60} minutes. Do not power off; check the dash.")

        # -- 3. unit reboots by itself ----------------------------------------
        on_step("verify")
        self.log("Update installed. The unit is rebooting by itself; waiting for it to come back ...")
        self.close()
        if not self._wait_for_unit(WEB_UPDATE_BACK_TIMEOUT):
            self.log("The unit didn't answer again in time. If this computer joined another Wi-Fi "
                     "network during the reboot, rejoin the IC7's and check the version.")
            return {"before": before, "after": "unknown", "version": None, "display": None, "rebooted": True}
        after = self.detect_layout()
        display, version = self._read_version() if after in ("v5", "both") else (None, None)
        if display and display_before and display == display_before:
            self.log(f"WARNING: the unit still reports v{display} after the update. If the package was a newer "
                     "version, it didn't take — check the dash's update message.")
        else:
            self.log(f"Firmware installed. GARW device reports v{display or '?'} (was v{display_before or '?'}).")
        return {"before": before, "after": after, "version": version, "display": display, "rebooted": True,
                "unchanged": bool(display and display_before and display == display_before)}

    def install_firmware(self, archive_path: str, on_step=lambda step: None) -> dict:
        """
        Apply a GARW firmware package (a .zip holding <name>.tar.cpt, or the .tar.cpt itself):
          1. upload to /mnt on the unit
          2. ccrypt -d -K <passphrase read from the GARW binary>   (on the unit; local ccrypt fallback)
          3. tar xf into /mnt, run /mnt/run (the package's own installer), sync
          4. verify /opt/IC7/bin/IC7 and report the new version
        Caller reboots unless result['rebooted'] is set.
        Returns {'before': layout, 'after': layout, 'version': float|None, 'display': str|None}.

        Firmware 5.97+ has its own web updater: when the unit runs 5.97 or later and answers GET /update,
        the package goes there instead (install_firmware_web), and the unit reboots by itself.
        """
        import shutil
        import tarfile
        import tempfile

        # Firmware 5.97+ only (a unit whose version can't be read is judged by the endpoint alone), and the
        # dash's own updater only takes the file under its real name: version….zip or version….cpt.
        fw_display, fw_number = self._read_version()
        web_ok = fw_number is None or fw_number >= WEB_UPDATE_MIN_VERSION - 1e-9
        fname = os.path.basename(archive_path).lower()
        web_name = fname.startswith("version") and fname.endswith((".zip", ".cpt"))
        if not web_ok:
            self.log(f"Unit runs firmware v{fw_display} (the built-in web updater needs {WEB_UPDATE_MIN_VERSION:.2f}+): "
                     "installing over SSH.")
        elif not web_name and self.web_update_status() is not None:
            self.log("This unit has the built-in web updater, but it only accepts packages under their original "
                     "name (version….zip or version….cpt): installing over SSH instead.")
        if web_ok and web_name:
            if zipfile.is_zipfile(archive_path):
                with zipfile.ZipFile(archive_path) as zf:
                    cpts = [n for n in zf.namelist() if n.lower().endswith(".tar.cpt") and not n.startswith("__MACOSX")]
                if len(cpts) != 1:
                    raise RuntimeError(f"Expected exactly one .tar.cpt inside the zip, found {len(cpts)}: {cpts[:5]}")
            status = self.web_update_status()
            if status is not None:
                return self.install_firmware_web(archive_path, status, on_step)
            self.log(f"This unit doesn't answer the built-in web updater (firmware before {WEB_UPDATE_MIN_VERSION:.2f}): "
                     "installing over SSH.")

        # -- unpack the outer zip locally ---------------------------------
        src = archive_path
        tmpdir = tempfile.mkdtemp(prefix="garw_fw_")
        try:
            if zipfile.is_zipfile(src):
                with zipfile.ZipFile(src) as zf:
                    cpts = [n for n in zf.namelist() if n.lower().endswith(".tar.cpt") and not n.startswith("__MACOSX")]
                    if len(cpts) != 1:
                        raise RuntimeError(f"Expected exactly one .tar.cpt inside the zip, found {len(cpts)}: {cpts[:5]}")
                    self.log(f"Extracting {cpts[0]} from {os.path.basename(src)} ...")
                    src = zf.extract(cpts[0], tmpdir)
            if not src.lower().endswith(".tar.cpt"):
                raise RuntimeError("Firmware must be a .zip containing a .tar.cpt, or the .tar.cpt itself.")
            size = os.path.getsize(src)
            base = os.path.basename(src)
            self.log(f"Firmware package: {base}  ({size / 1024 / 1024:.1f} MB)")

            before = self.detect_layout()
            if before == "none":
                raise RuntimeError(f"Neither {BINARY_PATH} nor {LEGACY_DIR} found — refusing to flash an unknown device.")
            self.log(f"Unit layout before update: {before}")
            _, v4_before, _ = self._run(f"stat -c '%s %Y' {_sq(LEGACY_BINARY_PATH)} 2>/dev/null")
            passphrase = self.read_firmware_passphrase(before)

            # -- where to decrypt --------------------------------------------
            rc, which, _ = self._run("which ccrypt 2>/dev/null")
            unit_ccrypt = rc == 0 and which.strip()
            local_ccrypt = None if unit_ccrypt else self._local_ccrypt()
            if not unit_ccrypt and not local_ccrypt:
                raise RuntimeError("ccrypt is not available on the unit or on this computer, so the package "
                                   "cannot be decrypted. Install ccrypt locally (brew install ccrypt / apt install ccrypt).")
            upload_path = src
            remote_name = base
            if local_ccrypt:
                self.log(f"Unit has no ccrypt — decrypting locally with {local_ccrypt} ...")
                dec = os.path.join(tmpdir, base[:-4])  # strip .cpt -> .tar
                with open(dec, "wb") as fh:
                    r = subprocess.run([local_ccrypt, "-d", "-K", passphrase, "-c", src],
                                       stdout=fh, stderr=subprocess.PIPE, timeout=600)
                if r.returncode != 0:
                    raise RuntimeError("Local ccrypt failed: " + r.stderr.decode(errors="replace").strip())
                with tarfile.open(dec) as tf:
                    names = tf.getnames()
                if "run" not in names and "./run" not in names:
                    raise RuntimeError("Decrypted archive has no 'run' installer script — not a GARW firmware package.")
                upload_path, remote_name, size = dec, base[:-4], os.path.getsize(dec)
                self.log(f"  decrypted OK: {len(names)} entries, run script present")

            # -- space check on the unit -------------------------------------
            rc, out, _ = self._run(f"df -k {FIRMWARE_SCRATCH} | tail -1")
            free_kb = 0
            parts = out.split()
            if len(parts) >= 4 and parts[3].isdigit():
                free_kb = int(parts[3])
            need_kb = int(size / 1024 * 2.3) + 4096
            if free_kb and free_kb < need_kb:
                raise RuntimeError(f"{FIRMWARE_SCRATCH} has {free_kb // 1024} MB free; the update needs about "
                                   f"{need_kb // 1024} MB to unpack. Free space on the unit first.")
            self.log(f"{FIRMWARE_SCRATCH}: {free_kb // 1024} MB free (need ≈{need_kb // 1024} MB)")
            self._run(f"rm -rf {FIRMWARE_SCRATCH}/opt {FIRMWARE_SCRATCH}/build {FIRMWARE_SCRATCH}/etc "
                      f"{FIRMWARE_SCRATCH}/usr {FIRMWARE_SCRATCH}/run {FIRMWARE_SCRATCH}/*.tar {FIRMWARE_SCRATCH}/*.tar.cpt")

            # -- upload --------------------------------------------------------
            on_step("upload")
            remote = f"{FIRMWARE_SCRATCH}/{remote_name}"
            self.log(f"Uploading {remote_name} → {remote} ...")
            FILE_LOG.info("SFTP put firmware %s -> %s (%d bytes)", upload_path, remote, size)
            sftp = self.client.open_sftp()
            try:
                sftp.put(upload_path, remote, callback=lambda done, total: self.progress(done, total))
            finally:
                sftp.close()
            rc, out, _ = self._run(f"wc -c < {_sq(remote)}")
            if rc != 0 or int(out.strip() or 0) != size:
                raise RuntimeError(f"Upload size mismatch ({out.strip()} vs {size} bytes) — not applying.")
            self.log("Upload verified.")

            # -- decrypt + extract on the unit ---------------------------------
            on_step("unpack")
            if unit_ccrypt:
                self.log(f"Decrypting on the unit: ccrypt -d -K ***** {remote_name}")
                rc, out, err = self._run(f"cd {FIRMWARE_SCRATCH} && ccrypt -d -K {_sq(passphrase)} {_sq(remote_name)}", timeout=900)
                if rc != 0:
                    raise RuntimeError(f"ccrypt failed on the unit: {(err or out).strip()}")
                tar_name = remote_name[:-4]
            else:
                tar_name = remote_name
            self.log(f"Extracting {tar_name} in {FIRMWARE_SCRATCH} ...")
            rc, out, err = self._run(f"cd {FIRMWARE_SCRATCH} && tar xf {_sq(tar_name)} && rm -f {_sq(tar_name)} && sync", timeout=900)
            if rc != 0:
                raise RuntimeError(f"tar failed on the unit: {(err or out).strip()}")
            if not self._remote_exists(f"{FIRMWARE_SCRATCH}/run"):
                raise RuntimeError(f"Package has no {FIRMWARE_SCRATCH}/run installer — aborting before touching the system.")
            rc, out, _ = self._run(f"ls {FIRMWARE_SCRATCH}")
            self.log("Unpacked: " + " ".join(out.split()))

            # -- run the package's installer -------------------------------------
            on_step("install")
            self.log(f"Running {FIRMWARE_SCRATCH}/run — do not power off the unit ...")
            rc, out, err = self._run(f"cd {FIRMWARE_SCRATCH} && sh ./run; echo \"@@rc=$?\"; sync", timeout=1200)
            m = re.search(r"@@rc=(\d+)", out)
            run_rc = int(m.group(1)) if m else rc
            for line in (out.replace(m.group(0), "") if m else out).strip().splitlines():
                self.log(f"  run: {line}")
            if err.strip():
                for line in err.strip().splitlines():
                    self.log(f"  run! {line}")
            if run_rc != 0:
                raise RuntimeError(f"The firmware's run script exited with status {run_rc}. "
                                   "Check the log above; the unit may be partially updated — do not power off, "
                                   "retry the install.")
            self.log(f"Cleaning up {FIRMWARE_SCRATCH} ...")
            self._run(f"rm -rf {FIRMWARE_SCRATCH}/run {FIRMWARE_SCRATCH}/*.tar {FIRMWARE_SCRATCH}/*.tar.cpt "
                      f"{FIRMWARE_SCRATCH}/opt {FIRMWARE_SCRATCH}/build {FIRMWARE_SCRATCH}/etc {FIRMWARE_SCRATCH}/usr; sync")

            # -- verify ------------------------------------------------------------
            on_step("verify")
            after = self.detect_layout()
            display, version = self._read_version() if after in ("v5", "both") else (None, None)
            if after == "v4" and before == "v4":
                # A v4 package (e.g. 4.55) updates the v4 app in /opt/Garw_IC7 and never creates /opt/IC7: that's
                # success, as long as the v4 binary was actually replaced. (v4 has no version.txt to read.)
                _, v4_after, _ = self._run(f"stat -c '%s %Y' {_sq(LEGACY_BINARY_PATH)} 2>/dev/null")
                m = re.search(r"version[_ -]?v?(\d+(?:\.\d+)+)", os.path.basename(archive_path), re.I)
                pkg_ver = m.group(1) if m else None
                if v4_after.strip() and v4_after.strip() == v4_before.strip():
                    self.log(f"WARNING: {LEGACY_BINARY_PATH} wasn't changed by the installer — check the log above.")
                self.log(f"Firmware installed. The unit is on v4 firmware ({LEGACY_DIR})"
                         + (f", package {pkg_ver}" if pkg_ver else "") + ". To reach v5, install the v4 → v5 package next.")
                return {"before": before, "after": after, "version": None, "display": pkg_ver, "v4": True,
                        "unchanged": bool(v4_after.strip() and v4_after.strip() == v4_before.strip())}
            if after not in ("v5", "both"):
                raise RuntimeError(f"After running the installer {BINARY_PATH} is still missing (layout: {after}).")
            self.log(f"Firmware installed. Layout: {before} → {after}; GARW device reports "
                     + (f"v{display} ({self._version_source})" if display else "v5+ (number unreadable)"))
            return {"before": before, "after": after, "version": version, "display": display}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def remove_legacy_dir(self) -> bool:
        """Delete /opt/Garw_IC7 (v4 remnants). Caller must have confirmed."""
        self.log(f"Removing legacy {LEGACY_DIR} ...")
        rc, _, err = self._run(f"rm -rf {_sq(LEGACY_DIR)} && sync", timeout=120)
        if rc != 0 or self._remote_exists(LEGACY_DIR):
            raise RuntimeError(f"Could not remove {LEGACY_DIR}: {err.strip()}")
        self.log(f"{LEGACY_DIR} removed.")
        return True

    # -- restart just the dash application (no OS reboot) ---------------------
    def restart_dash_app(self, timeout: float = 12.0) -> bool:
        """
        Kill /opt/IC7/bin/IC7 and start it again, keeping the boot-time environment.
        /etc/init.d/S50screen's `stop` only echoes, so a plain stop/start would leave two
        IC7 processes running; instead we read the live process's environment and cwd from
        /proc, kill it, wait for it to go, and relaunch detached (setsid) so it survives
        the SSH session closing. Falls back to `S50screen start` if IC7 wasn't running.
        """
        self.log("Restarting the GARW binary …")
        if self.detect_layout() == "v4":
            raise RuntimeError("Restart only knows the v5 GARW binary; this device is on v4 firmware. "
                               "Use 'Reboot device' instead (or update to v5 from the Firmware / System Info tab).")
        rc, out, _ = self._run("pidof IC7 2>/dev/null || pgrep -x IC7 2>/dev/null")
        pids = out.split()
        env_lines, cwd = [], "/"
        if pids:
            pid = pids[0]
            rc, envout, _ = self._run(f"tr '\\0' '\\n' < /proc/{pid}/environ 2>/dev/null")
            env_lines = [l for l in envout.splitlines() if "=" in l and not l.startswith(("SSH_", "PWD=", "OLDPWD=", "_="))]
            rc, cwdout, _ = self._run(f"readlink /proc/{pid}/cwd 2>/dev/null")
            cwd = cwdout.strip() or "/"
            self.log(f"  GARW binary pid {pid}, {len(env_lines)} env var(s) captured, cwd {cwd}")
            self._run(f"kill {' '.join(pids)} 2>/dev/null")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                rc, out, _ = self._run("pidof IC7 2>/dev/null || pgrep -x IC7 2>/dev/null")
                if not out.strip():
                    break
                time.sleep(0.3)
            else:
                self.log("  GARW binary did not exit on SIGTERM — forcing")
                self._run("kill -9 $(pidof IC7 2>/dev/null || pgrep -x IC7) 2>/dev/null; sleep 0.5")
        else:
            self.log("  GARW binary was not running")
        if env_lines:
            envs = " ".join(_sq(l) for l in env_lines)
            cmd = (f"cd {_sq(cwd)} && (setsid env -i {envs} {BINARY_PATH} >/dev/null 2>&1 </dev/null &) "
                   f"|| (nohup env -i {envs} {BINARY_PATH} >/dev/null 2>&1 </dev/null &)")
        else:
            cmd = ("(setsid /etc/init.d/S50screen start >/dev/null 2>&1 </dev/null &) "
                   "|| (nohup /etc/init.d/S50screen start >/dev/null 2>&1 </dev/null &)")
        self._run(cmd, timeout=15)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.5)
            rc, out, _ = self._run("pidof IC7 2>/dev/null || pgrep -x IC7 2>/dev/null")
            if out.strip():
                self.log(f"GARW binary restarted (pid {out.split()[0]}).")
                return True
        raise RuntimeError("GARW binary did not come back after restart — use 'Reboot device' to recover.")

    # -- reboot --------------------------------------------------------------
    def reboot(self):
        self.log("Issuing 'reboot now' ...")
        try:
            chan = self.client.get_transport().open_session()
            chan.settimeout(5)
            chan.exec_command("reboot now")
            try:
                chan.recv_exit_status()
            except Exception:
                pass
        except Exception as e:  # connection reset during reboot is normal
            self.log(f"(connection closed during reboot: {e})")
        self.log("Reboot command sent. The cluster will restart in a moment.")

    # -- one-shot convenience (used by CLI and tests) -----------------------
    def run(self, pkgs, do_reboot: bool = True):
        if isinstance(pkgs, DashPackage):
            pkgs = [pkgs]
        try:
            self.connect()
            self.check_version()
            self.upload_all(pkgs)
            if do_reboot:
                self.reboot()
        finally:
            self.close()


Uploader = IC7Device  # backwards-compatible name


# --------------------------------------------------------------------------- #
#  Remote controller (UDP D-pad, replaces the discontinued phone apps)
# --------------------------------------------------------------------------- #
CONTROL_PORT = 1234
BTN = {"none": b"\x01\x00", "up": b"\x01\x01", "down": b"\x01\x02", "left": b"\x01\x04", "right": b"\x01\x08"}
HEARTBEAT_S = 0.2          # the unit latches the last byte; 01 00 every 200 ms = "nothing pressed"
SETTINGS_HOLD_S = 3.0      # 's': Left held 3 s, then Right (the original script used 5 s)
OS_SETTINGS_HOLD_S = 3.0   # hold Left or Right this long to enter the OS main settings
SETTINGS_FLIP_S = 2.0      # after saving a settings file: Right, wait this long, Left (dash re-reads its file)


# Newer firmware serves its own controller page from the dash app's web server (the same server as the
# /update firmware updater). The Controller tab can open that page instead of using the UDP pad.
WEB_CONTROLLER_PATH = "/"
WEB_CONTROLLER_SIZE = (440, 860)   # a phone-shaped window: the page is made for phones


def web_controller_url(host: str) -> str:
    return f"http://{host}{WEB_CONTROLLER_PATH}"


def probe_web_controller(host: str, timeout: float = 3) -> Optional[str]:
    """The page's <title> ('' when it has none) if the unit serves a web page at /, else None
    (older firmware, unit not reachable, or not a GARW)."""
    try:
        conn = http.client.HTTPConnection(host, WEB_UPDATE_PORT, timeout=timeout)
        try:
            conn.request("GET", WEB_CONTROLLER_PATH)
            resp = conn.getresponse()
            body = resp.read(256 * 1024)
            ctype = resp.getheader("Content-Type") or ""
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return None
    text = body.decode("utf-8", errors="replace")
    if resp.status != 200 or ("html" not in ctype.lower() and "<html" not in text[:2000].lower()):
        return None
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


WEB_CONTROLLER_NO_VIEWER = 3       # exit code: no web view on this computer, the parent opens the browser


def run_web_controller(url: str, title: Optional[str] = None) -> int:
    """The unit's web controller in its own window (a second process, like the Lap Analysis window).
    Uses the system's own web view through pywebview (WebKit on macOS, Edge WebView2 on Windows, GTK/Qt on
    Linux), else Qt WebEngine when installed. Exits WEB_CONTROLLER_NO_VIEWER when neither works."""
    log_path = LOG_DIR / "web_controller.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None or getattr(sys, "frozen", False):
            sys.stdout = fh
        if sys.stderr is None or getattr(sys, "frozen", False):
            sys.stderr = fh
    except OSError:
        pass
    title = title or f"GARW Controller — {urllib.parse.urlsplit(url).hostname or url}"
    w, h = WEB_CONTROLLER_SIZE
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  web controller {url}", flush=True)
    try:
        import webview                                  # pywebview
        webview.create_window(title, url, width=w, height=h, min_size=(320, 480), text_select=False)
        print("opening the window with pywebview", flush=True)
        webview.start(private_mode=True)
        return 0
    except ImportError:
        print("pywebview isn't installed", flush=True)
    except Exception as e:                              # noqa: BLE001  (no WebView2 runtime, no GTK/Qt backend …)
        print(f"pywebview couldn't open a window: {e!r}", flush=True)
    try:
        from PySide6 import QtCore, QtWidgets
        from PySide6.QtWebEngineWidgets import QWebEngineView
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
        view = QWebEngineView()
        view.setWindowTitle(title)
        view.resize(w, h)
        view.load(QtCore.QUrl(url))
        view.show()
        print("window open (Qt WebEngine)", flush=True)
        return app.exec()
    except ImportError:
        print("Qt WebEngine isn't installed", flush=True)
    except Exception as e:                              # noqa: BLE001
        print(f"Qt WebEngine couldn't open a window: {e!r}", flush=True)
    return WEB_CONTROLLER_NO_VIEWER


class Controller:
    """
    Background sender for the IC7's UDP button protocol.

    Protocol (from GARWController.js): two bytes, 0x01 then a button mask
    (0x01 up, 0x02 down, 0x04 left, 0x08 right, 0x00 none). The unit keeps the
    last received state until the next packet, so:
      * a tap      = button byte, then 01 00
      * a hold     = keep sending the button byte (or stay silent), then 01 00
      * heartbeat  = 01 00 every 200 ms while idle, so a lost release can't stick
    Repeat mode alternates button/none at `rate` Hz while a key is held, so a
    value under the cursor increments quickly — exactly like tapping fast.
    """

    def __init__(self, host: Optional[str] = None, port: int = CONTROL_PORT, on_send=None):
        self.host, self.port = host or HOST, port
        self.on_send = on_send or (lambda name, data: None)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.lock = threading.Lock()
        self.held: Optional[str] = None       # button currently held via keyboard/mouse
        self.mode = "repeat"                  # "repeat" (fast taps) or "hold" (continuous)
        self.rate = 5.0                       # taps per second in repeat mode (8 skipped screens on the unit)
        self.hold_until = 0.0                 # timed hold (OS settings / 's' sequence)
        self.hold_button: Optional[str] = None
        self.after_hold: Optional[str] = None  # button to tap when a timed hold ends
        self.enabled = False
        self.sent = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # -- raw ---------------------------------------------------------------
    def _send(self, name: str):
        try:
            self.sock.sendto(BTN[name], (self.host, self.port))
            self.sent += 1
            self.on_send(name, BTN[name])
        except OSError:
            pass

    # -- public ------------------------------------------------------------
    def tap(self, name: str):
        with self.lock:
            self._send(name)
            self._send("none")

    def press(self, name: str):
        with self.lock:
            self.held = name

    def release(self, name: Optional[str] = None):
        with self.lock:
            if name is None or self.held == name:
                self.held = None
                self._send("none")

    def hold(self, name: str, seconds: float, then: Optional[str] = None):
        """Timed hold (e.g. Left for 3 s to open the OS settings)."""
        with self.lock:
            self.hold_button, self.after_hold = name, then
            self.hold_until = time.monotonic() + seconds
            self._send(name)

    def settings_sequence(self):
        """The 's' key: Left held SETTINGS_HOLD_S seconds, then Right."""
        self.hold("left", SETTINGS_HOLD_S, then="right")

    def cancel(self):
        with self.lock:
            self.held = None
            self.hold_until = 0.0
            self.hold_button = self.after_hold = None
            self._send("none")

    def holding_for(self) -> float:
        """Seconds left on a timed hold (0 if none)."""
        return max(0.0, self.hold_until - time.monotonic()) if self.hold_button else 0.0

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    # -- sender loop -------------------------------------------------------
    def _loop(self):
        last_hb = 0.0
        phase = False
        next_tick = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            with self.lock:
                if not self.enabled:
                    delay = 0.1
                elif self.hold_button:
                    if now >= self.hold_until:
                        then, self.hold_button, self.after_hold = self.after_hold, None, None
                        if then:
                            self._send(then)
                        self._send("none")
                        last_hb = now
                    else:
                        self._send(self.hold_button)   # re-assert so a dropped packet can't cut the hold short
                    delay = HEARTBEAT_S
                elif self.held:
                    # Left/Right are always a real hold: holding one is how you reach the OS settings,
                    # and repeated taps would only flip screens. Repeat mode is for stepping values (Up/Down).
                    if self.mode == "hold" or self.held in ("left", "right"):
                        self._send(self.held)
                        delay = HEARTBEAT_S
                    else:
                        phase = not phase
                        self._send(self.held if phase else "none")
                        delay = 0.5 / max(self.rate, 0.5)
                else:
                    if now - last_hb >= HEARTBEAT_S:
                        self._send("none")
                        last_hb = now
                    delay = 0.05
            next_tick = max(next_tick + delay, now)
            self._stop.wait(max(0.0, next_tick - time.monotonic()))


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #
def _fmt_date(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16]


RETRO_FONT_FILE = "PressStart2P.ttf"      # bundled in assets/ (SIL Open Font License)
RETRO_FONT_FAMILY = "Press Start K"       # the family name inside that TTF


def set_process_app_name(name: str) -> None:
    """When run as a plain script on macOS the Dock/menu bar call the app "Python".
    Rewrite the process's own bundle info before Cocoa starts so it says GARW Genie.
    (A built .app has a real Info.plist and needs none of this.)"""
    if platform.system() != "Darwin" or getattr(sys, "frozen", False):
        return
    try:
        import ctypes
        import ctypes.util
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
        cf.CFBundleGetMainBundle.restype = ctypes.c_void_p
        cf.CFBundleGetInfoDictionary.restype = ctypes.c_void_p
        cf.CFBundleGetInfoDictionary.argtypes = [ctypes.c_void_p]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFDictionarySetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        kCFStringEncodingUTF8 = 0x08000100

        def cfstr(t):
            return cf.CFStringCreateWithCString(None, t.encode("utf-8"), kCFStringEncodingUTF8)
        info = cf.CFBundleGetInfoDictionary(cf.CFBundleGetMainBundle())
        if info:
            for key in ("CFBundleName", "CFBundleDisplayName"):
                cf.CFDictionarySetValue(info, cfstr(key), cfstr(name))
    except Exception:
        pass


def register_font(path: Path) -> bool:
    """Make a TTF visible to Tk for this process without a system install.
    Windows: GDI private font. macOS: CoreText process-scope registration.
    Linux: copy into ~/.fonts and refresh fontconfig. Best effort; returns success."""
    try:
        system = platform.system()
        if system == "Windows":
            import ctypes
            FR_PRIVATE = 0x10
            n = ctypes.windll.gdi32.AddFontResourceExW(str(path), FR_PRIVATE, 0)
            return n > 0
        if system == "Darwin":
            import ctypes
            import ctypes.util
            cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
            ct = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreText"))
            cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
            cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
            ct.CTFontManagerRegisterFontsForURL.restype = ctypes.c_bool
            ct.CTFontManagerRegisterFontsForURL.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
            b = str(path).encode("utf-8")
            url = cf.CFURLCreateFromFileSystemRepresentation(None, b, len(b), False)
            kCTFontManagerScopeProcess = 1
            ok = ct.CTFontManagerRegisterFontsForURL(url, kCTFontManagerScopeProcess, None)
            cf.CFRelease(ctypes.c_void_p(url))
            return bool(ok)
        # Linux / other X11
        import shutil
        dest = Path.home() / ".fonts" / path.name
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, dest)
            subprocess.run(["fc-cache", "-f", str(dest.parent)], capture_output=True, timeout=30)
        return True
    except Exception:
        return False


# Dark "cockpit" palette. Everything visual hangs off these so a re-skin is one edit.
# ---------- vehicle setup file (IC7 firmware with /vehicle, 6.14+) ----------
# The IC7 keeps a whole vehicle setup (CAN speeds, 24 channels, 33 inputs) in one text file,
# /opt/IC7/channels/vehicle.txt. Its web server serves and takes it:
#   GET /vehicle (text) · POST /vehicle (checked; refused with a list of problems) ·
#   POST /vehicle/apply + GET /vehicle/apply (state) · GET /vehicle/info · POST /vehicle/restore
# Genie edits the rows in a table and writes the file back in the same layout.
VEHICLE_CHANNEL_SOURCES = (["0"] + [f"ana{n}" for n in range(1, 9)] + ["freq1", "freq2"]
                           + [f"can1_{n}" for n in range(8)] + [f"can2_{n}" for n in range(8)]
                           + [f"ntc{n}" for n in range(4, 9)] + [f"sensor{n}" for n in range(1, 7)])
VEHICLE_INPUT_SOURCES = (["0"] + [f"in_{n}" for n in range(1, 21)]
                         + [f"can1_{n}" for n in range(8)] + [f"can2_{n}" for n in range(8)]
                         + [f"p1_{n}" for n in (3, 4, 5, 8, 9, 10, 11, 12, 13, 15, 16, 18, 21, 22, 23, 24)]
                         + [f"p2_{n}" for n in (1, 9, 10, 17, 19, 20)])
VEHICLE_INPUT_BITS = [str(n) for n in range(9)]        # 0-7 = bit of the CAN byte, 8 = wired input
VEHICLE_CAN_SPEEDS = ("250", "500", "1000")
VEHICLE_CHANNEL_COLUMNS = ("line", "name", "source", "low_byte", "can_id", "scale", "offset")
VEHICLE_INPUT_COLUMNS = ("line", "name", "source", "bit", "can_id")
# [sensors] (IC7 sends it from 6.14 on): the 6 resistance-sender curves, 3 points each
VEHICLE_SENSOR_COLUMNS = ("curve", "name", "type", "r_low", "r_mid", "r_high", "value_low", "value_mid", "value_high")


class VehicleFile:
    """A vehicle.txt kept as its lines, so notes and layout survive an edit. Settings and table rows are
    read from the lines and written back into them (a missing setting is added to its section)."""

    def __init__(self, text: str):
        self.lines = text.replace("\r\n", "\n").split("\n")

    @classmethod
    def read_ok(cls, text: str) -> "VehicleFile":
        if not re.search(r"^\s*format\s*=\s*1\s*(#.*)?$", text, re.M):
            raise ValueError("This is not an IC7 vehicle file (no 'format = 1' line).")
        return cls(text)

    def text(self) -> str:
        return "\n".join(self.lines)

    def _sections(self):
        section = ""
        for index, raw in enumerate(self.lines):
            stripped = raw.split("#", 1)[0].strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip().lower()
                continue
            yield index, section, stripped

    def setting(self, key: str, default: str = "") -> str:
        for _index, section, stripped in self._sections():
            if section in ("", "can") and "=" in stripped:
                name, value = (part.strip() for part in stripped.split("=", 1))
                if name.lower() == key:
                    return value
        return default

    def set_setting(self, key: str, value: str, note: str = "") -> None:
        for index, section, stripped in self._sections():
            if section in ("", "can") and "=" in stripped and stripped.split("=", 1)[0].strip().lower() == key:
                old = self.lines[index]
                comment = old[old.index("#"):] if "#" in old else ""
                self.lines[index] = f"{key} = {value}" + (f"    {comment}" if comment else "")
                return
        line = f"{key} = {value}" + (f"    # {note}" if note else "")
        for index, raw in enumerate(self.lines):                 # add it at the end of [can]
            if raw.strip().lower() == "[can]":
                end = index + 1
                while end < len(self.lines) and self.lines[end].strip() and not self.lines[end].strip().startswith("["):
                    end += 1
                self.lines.insert(end, line)
                return
        self.lines.append(line)

    def rows(self, section_name: str) -> list:
        result = []
        for _index, section, stripped in self._sections():
            if section == section_name and stripped and stripped.split()[0].isdigit():
                result.append(stripped.split())
        return result

    def set_row(self, section_name: str, columns: list) -> None:
        widths = {"channels": (5, 16, 9, 10, 12, 9), "inputs": (5, 16, 9, 5)}.get(section_name, (6, 18, 8, 10, 10, 10, 10, 10))
        text = "  " + "".join(f"{value:<{width - 1}} " for value, width in zip(columns, widths)) + columns[-1]   # always a space, also after a long value
        for index, section, stripped in self._sections():
            if section == section_name and stripped and stripped.split()[0] == columns[0]:
                self.lines[index] = text
                return
        raise ValueError(f"line {columns[0]} not found in [{section_name}]")


WEB_PORTS = [WEB_UPDATE_PORT, 8080]     # the IC7's web server: port 80, or 8080 when 80 isn't available


def vehicle_request(host: str, method: str, path: str, body: bytes = b"", timeout: float = 15):
    """HTTP to the IC7's web server. Returns (status, bytes); status 0 = no answer. Tries the port that answered
    last first; another port only when the connection is refused (so an unreachable unit costs one timeout)."""
    for port in list(WEB_PORTS):
        try:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            try:
                headers = {"Content-Type": "text/plain; charset=utf-8"} if method == "POST" else {}
                conn.request(method, path, body=body if method == "POST" else None, headers=headers)
                resp = conn.getresponse()
                if WEB_PORTS[0] != port:                 # remember it for next time
                    WEB_PORTS.remove(port)
                    WEB_PORTS.insert(0, port)
                return resp.status, resp.read()
            finally:
                conn.close()
        except ConnectionRefusedError:
            continue
        except (OSError, http.client.HTTPException):
            return 0, b""
    return 0, b""


def parse_settings_odometer(data: bytes) -> Optional[Tuple[float, Optional[str]]]:
    """(odometer in km, the units the dash shows: 'km' | 'mi' | None) from a GET /settings answer (IC7 6.13+:
    info.odometer_km — always km, to 0.1 km; the 'odometer_units' setting: 0 = km, 1 = miles). None when there's no
    reading, or it's 0 (just after start-up: not ready yet)."""
    try:
        reply = json.loads((data or b"").decode("utf-8", errors="replace"))
        km = float((reply.get("info") or {}).get("odometer_km"))
    except (ValueError, TypeError, AttributeError):
        return None
    if not km > 0:
        return None
    dash_units = None
    for entry in reply.get("settings") or []:
        if isinstance(entry, dict) and entry.get("id") == "odometer_units":
            try:
                dash_units = "mi" if int(float(entry.get("value"))) == 1 else "km"
            except (TypeError, ValueError):
                pass
    return km, dash_units


def unit_odometer(host: str, timeout: float = 4, tries: int = 3) -> Optional[Tuple[float, Optional[str]]]:
    """The odometer from the unit (IC7 6.13+: GET /settings), as (km, dash units) — or None. A 0 reading right
    after start-up means not ready: ask again, a second apart, up to `tries` times."""
    for attempt in range(max(1, tries)):
        status, data = vehicle_request(host, "GET", "/settings", timeout=timeout)
        if status != 200:
            return None                                  # no answer, or firmware without /settings
        got = parse_settings_odometer(data)
        if got is not None:
            return got
        if attempt + 1 < tries:
            time.sleep(1.0)
    return None


def vehicle_json(host: str, method: str, path: str, body: bytes = b"", timeout: float = 15) -> dict:
    status, data = vehicle_request(host, method, path, body, timeout)
    if status == 0:
        return {"ok": False, "error": f"The IC7 at {host} did not answer."}
    try:
        reply = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError:
        return {"ok": False, "error": f"Unexpected answer from the IC7 (HTTP {status})."}
    return reply if isinstance(reply, dict) else {"ok": False, "error": "Unexpected answer from the IC7."}


PALETTE = {
    "bg":       "#0f1216",   # window
    "panel":    "#171b21",   # cards / tabs
    "field":    "#1f242c",   # entries, tables, log
    "line":     "#2a303a",   # borders
    "hover":    "#262c36",
    "text":     "#e8ebf0",
    "muted":    "#8a93a3",
    "accent":   "#ff7a1a",   # GARW orange — primary actions
    "accent_hi": "#ff9447",
    "ok":       "#3ddc84",
    "warn":     "#ffb648",
    "err":      "#ff5c5c",
    "sel":      "#2d3a4d",
}


def apply_theme(root, tk, ttk, retro: bool = True) -> dict:
    """Dark ttk theme built on 'clam' (the only stock theme that honours colours everywhere).
    With retro=True and the bundled Press Start 2P font available, every widget uses it."""
    P = PALETTE
    is_mac = platform.system() == "Darwin"
    ui_font = ("SF Pro Text", 12) if is_mac else ("Segoe UI", 10) if platform.system() == "Windows" else ("TkDefaultFont", 10)
    mono = ("Menlo", 11) if is_mac else ("Consolas", 10) if platform.system() == "Windows" else ("DejaVu Sans Mono", 10)
    title_font = (ui_font[0], 18, "bold")
    retro_on = False
    if retro:
        import tkinter.font as tkfont
        ttf = asset_path(RETRO_FONT_FILE)
        if ttf:
            register_font(ttf)   # harmless if already registered before Tk started
        fams = set(tkfont.families(root))
        fam = next((f for f in (RETRO_FONT_FAMILY, "Press Start 2P") if f in fams), None)
        if not fam:
            # families() can lag behind registration — ask Tk to resolve the name directly instead
            for cand in (RETRO_FONT_FAMILY, "Press Start 2P"):
                try:
                    if tkfont.Font(root, family=cand, size=8).actual("family") == cand:
                        fam = cand
                        break
                except tk.TclError:
                    pass
        if fam:
            # Press Start 2P is a pixel font: 8 px per em is its native grid, so sizes are kept
            # small and the whole UI scales up via tk scaling. It is monospaced, so it doubles as mono.
            ui_font = (fam, 8)
            mono = (fam, 8)
            title_font = (fam, 14)
            retro_on = True

    root.configure(bg=P["bg"])
    root.option_add("*Font", ui_font)
    # tk (non-ttk) widgets used by dialogs
    root.option_add("*Dialog.msg.font", ui_font)
    # Only colour the plain-tk widgets we actually use; a blanket *foreground breaks native
    # buttons in tk dialogs (light text on a light macOS button = invisible "Cancel").
    root.option_add("*Entry.background", P["field"])
    root.option_add("*Entry.foreground", P["text"])
    root.option_add("*Entry.insertBackground", P["text"])
    root.option_add("*Text.background", P["field"])
    root.option_add("*Text.foreground", P["text"])
    root.option_add("*Text.insertBackground", P["text"])
    root.option_add("*Listbox.background", P["field"])
    root.option_add("*Listbox.foreground", P["text"])

    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=P["panel"], foreground=P["text"], fieldbackground=P["field"],
                bordercolor=P["line"], lightcolor=P["panel"], darkcolor=P["panel"],
                troughcolor=P["field"], focuscolor=P["accent"], font=ui_font)
    s.configure("TFrame", background=P["panel"])
    s.configure("Bg.TFrame", background=P["bg"])
    s.configure("TLabel", background=P["panel"], foreground=P["text"])
    s.configure("Bg.TLabel", background=P["bg"], foreground=P["text"])
    s.configure("Title.TLabel", background=P["bg"], foreground=P["text"], font=title_font)
    s.configure("Muted.TLabel", background=P["panel"], foreground=P["muted"])
    s.configure("BgMuted.TLabel", background=P["bg"], foreground=P["muted"])
    s.configure("BgOk.TLabel", background=P["bg"], foreground=P["ok"])
    s.configure("BgWarn.TLabel", background=P["bg"], foreground=P["warn"])
    s.configure("BgErr.TLabel", background=P["bg"], foreground=P["err"])
    s.configure("Ok.TLabel", background=P["panel"], foreground=P["ok"])
    s.configure("Warn.TLabel", background=P["panel"], foreground=P["warn"])
    s.configure("Err.TLabel", background=P["panel"], foreground=P["err"])
    s.configure("Pill.TLabel", background=P["field"], foreground=P["muted"], padding=(10, 3))
    s.configure("TLabelframe", background=P["panel"], bordercolor=P["line"], lightcolor=P["line"],
                darkcolor=P["line"], relief="solid", borderwidth=1)
    s.configure("TLabelframe.Label", background=P["panel"], foreground=P["accent"],
                font=(ui_font[0], ui_font[1]) + (() if retro_on else ("bold",)))

    # Buttons: flat, dark; "Accent.TButton" for the primary action of each tab.
    s.configure("TButton", background=P["field"], foreground=P["text"], borderwidth=0,
                focusthickness=0, padding=(14, 7), relief="flat")
    s.map("TButton",
          background=[("disabled", P["panel"]), ("pressed", P["sel"]), ("active", P["hover"])],
          foreground=[("disabled", P["muted"])])
    s.configure("Icon.TButton", padding=(4, 7))   # a one-character button (e.g. Service → ⓘ)
    # Menubutton (e.g. Service → Add item): like a button, never the theme's white hover
    s.configure("TMenubutton", background=P["field"], foreground=P["text"], borderwidth=0, relief="flat",
                arrowcolor=P["text"], padding=(14, 7))
    s.map("TMenubutton",
          background=[("disabled", P["panel"]), ("pressed", P["sel"]), ("active", P["hover"])],
          foreground=[("disabled", P["muted"]), ("active", P["text"]), ("pressed", P["text"])],
          arrowcolor=[("disabled", P["muted"]), ("active", P["text"])])
    s.configure("Accent.TButton", background=P["accent"], foreground="#111318", font=(ui_font[0], ui_font[1]) + (() if retro_on else ("bold",)))
    s.map("Accent.TButton",
          background=[("disabled", P["line"]), ("pressed", P["accent"]), ("active", P["accent_hi"])],
          foreground=[("disabled", P["muted"])])
    s.configure("Big.Accent.TButton", background=P["accent"], foreground="#111318", padding=(18, 9),
                font=(ui_font[0], ui_font[1] + (0 if retro_on else 2)) + (() if retro_on else ("bold",)))
    s.map("Big.Accent.TButton",
          background=[("disabled", P["line"]), ("pressed", P["accent"]), ("active", P["accent_hi"])],
          foreground=[("disabled", P["muted"])])
    s.configure("Pad.TButton", background=P["field"], foreground=P["text"], padding=(0, 0),
                font=(ui_font[0], 20) + (() if retro_on else ("bold",)), width=4)
    s.map("Pad.TButton", background=[("pressed", P["accent"]), ("active", P["hover"])],
          foreground=[("pressed", "#111318")])
    s.configure("PadOn.TButton", background=P["accent"], foreground="#111318", padding=(0, 0),
                font=(ui_font[0], 20) + (() if retro_on else ("bold",)), width=4)
    s.configure("Danger.TButton", background=P["field"], foreground=P["err"])
    s.map("Danger.TButton", background=[("active", "#3a2326"), ("disabled", P["panel"])],
          foreground=[("disabled", P["muted"])])

    s.configure("Erase.TEntry", fieldbackground="#3a2326", foreground=P["err"], insertcolor=P["err"], bordercolor=P["err"],
                lightcolor=P["err"], darkcolor=P["err"], font=("TkDefaultFont", 12, "bold"), padding=6)
    s.configure("TEntry", fieldbackground=P["field"], foreground=P["text"], insertcolor=P["text"],
                bordercolor=P["line"], lightcolor=P["line"], darkcolor=P["line"], padding=6)
    s.map("TEntry", bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])],
          darkcolor=[("focus", P["accent"])],
          fieldbackground=[("disabled", P["panel"])], foreground=[("disabled", P["muted"])])

    s.configure("TCheckbutton", background=P["bg"], foreground=P["text"], indicatorcolor=P["field"],
                indicatorrelief="flat", padding=4)
    s.map("TCheckbutton", indicatorcolor=[("selected", P["accent"]), ("active", P["hover"])],
          background=[("active", P["bg"])])

    s.configure("TRadiobutton", background=P["panel"], foreground=P["text"], indicatorcolor=P["field"], padding=4)
    s.map("TRadiobutton", indicatorcolor=[("selected", P["accent"]), ("active", P["hover"])],
          background=[("active", P["panel"])])
    s.configure("Horizontal.TScale", background=P["panel"], troughcolor=P["field"], bordercolor=P["panel"],
                lightcolor=P["accent"], darkcolor=P["accent"], sliderlength=18)
    s.configure("TNotebook", background=P["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0),
                bordercolor=P["panel"], lightcolor=P["panel"], darkcolor=P["panel"])
    s.configure("TNotebook.Tab", background=P["bg"], foreground=P["muted"], padding=(18, 9),
                borderwidth=0, bordercolor=P["bg"], lightcolor=P["bg"], darkcolor=P["bg"],
                font=(ui_font[0], ui_font[1]) + (() if retro_on else ("bold",)))
    s.map("TNotebook.Tab",
          background=[("selected", P["panel"]), ("active", P["hover"])],
          foreground=[("selected", P["accent"]), ("active", P["text"])],
          bordercolor=[("selected", P["panel"]), ("active", P["hover"])],
          lightcolor=[("selected", P["panel"]), ("active", P["hover"])],
          darkcolor=[("selected", P["panel"]), ("active", P["hover"])],
          # clam expands *unselected* tabs by default, which makes the selected one look sunk;
          # pin both states so every tab sits on the same baseline.
          expand=[("selected", (0, 0, 0, 0)), ("!selected", (0, 0, 0, 0))],
          padding=[("selected", (18, 9)), ("!selected", (18, 9))])
    s.layout("TNotebook.Tab", [("Notebook.tab", {"sticky": "nswe", "children":
             [("Notebook.padding", {"side": "top", "sticky": "nswe", "children":
              [("Notebook.label", {"side": "top", "sticky": ""})]})]})])

    s.configure("Treeview", background=P["field"], fieldbackground=P["field"], foreground=P["text"],
                rowheight=28 if retro_on else 26, borderwidth=0, relief="flat")
    s.map("Treeview", background=[("selected", P["sel"])], foreground=[("selected", P["text"])])
    # lists whose rows are coloured by state (the service list): the colour stays when a row is selected
    s.configure("State.Treeview")
    s.map("State.Treeview", background=[("selected", P["sel"])], foreground=[])
    s.configure("Treeview.Heading", background=P["panel"], foreground=P["muted"], relief="flat",
                borderwidth=0, padding=(8, 6), anchor="center",
                font=(ui_font[0], ui_font[1] if retro_on else ui_font[1] - 1) + (() if retro_on else ("bold",)))
    s.map("Treeview.Heading", background=[("active", P["hover"])])
    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # drop the border

    s.configure("Horizontal.TProgressbar", background=P["accent"], troughcolor=P["field"],
                bordercolor=P["bg"], lightcolor=P["accent"], darkcolor=P["accent"], thickness=6)
    s.configure("Vertical.TScrollbar", background=P["line"], troughcolor=P["panel"], bordercolor=P["panel"],
                arrowcolor=P["muted"], relief="flat", width=10)
    s.map("Vertical.TScrollbar", background=[("active", P["muted"])])
    s.configure("Horizontal.TScrollbar", background=P["line"], troughcolor=P["panel"], bordercolor=P["panel"],
                arrowcolor=P["muted"], relief="flat", width=10)
    s.map("Horizontal.TScrollbar", background=[("active", P["muted"])])
    s.configure("TCombobox", fieldbackground=P["field"], background=P["field"], foreground=P["text"],
                arrowcolor=P["muted"], bordercolor=P["line"], lightcolor=P["line"], darkcolor=P["line"], padding=4)
    s.map("TCombobox", fieldbackground=[("readonly", P["field"])], foreground=[("readonly", P["text"])],
          selectbackground=[("readonly", P["field"])], selectforeground=[("readonly", P["text"])])
    root.option_add("*TCombobox*Listbox.background", P["field"])
    root.option_add("*TCombobox*Listbox.foreground", P["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", P["sel"])
    s.configure("TSeparator", background=P["line"])
    s.configure("TPanedwindow", background=P["bg"])
    return {"ui": ui_font, "mono": mono, "retro": retro_on}


def ask_string(root, tk, ttk, title: str, prompt: str, initial: str = "") -> Optional[str]:
    """Themed replacement for simpledialog.askstring (which uses unstyled tk widgets)."""
    P = PALETTE
    win = tk.Toplevel(root)
    win.title(title)
    win.configure(bg=P["panel"])
    win.transient(root)
    win.resizable(False, False)
    frm = ttk.Frame(win, padding=16)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text=prompt, wraplength=520, justify="left").pack(anchor="w")
    var = tk.StringVar(value=initial)
    ent = ttk.Entry(frm, textvariable=var, width=64)
    ent.pack(fill="x", pady=(10, 14))
    result = {"v": None}
    row = ttk.Frame(frm)
    row.pack(fill="x")

    def ok(_e=None):
        result["v"] = var.get().strip()
        win.destroy()

    def cancel(_e=None):
        win.destroy()
    ttk.Button(row, text="Cancel", command=cancel).pack(side="right")
    ttk.Button(row, text="OK", style="Accent.TButton", command=ok).pack(side="right", padx=(0, 8))
    win.bind("<Return>", ok)
    win.bind("<Escape>", cancel)
    # Minimising the main window hides this transient too; on macOS it doesn't always come
    # back with the parent (and the grab makes the app look frozen). Re-show it whenever the
    # main window is mapped or focused again.
    def restore(_e=None):
        try:
            if win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                ent.focus_set()
        except tk.TclError:
            pass
    root._dialog_restore = restore
    bind_ids = [root.bind("<Map>", restore, add="+"), root.bind("<FocusIn>", restore, add="+")]

    def _cleanup(_e=None):
        for seq, bid in zip(("<Map>", "<FocusIn>"), bind_ids):
            try:
                root.unbind(seq, bid)
            except tk.TclError:
                pass
        root._dialog_restore = None
    win.bind("<Destroy>", _cleanup, add="+")
    win.update_idletasks()
    x = root.winfo_rootx() + (root.winfo_width() - win.winfo_reqwidth()) // 2
    y = root.winfo_rooty() + (root.winfo_height() - win.winfo_reqheight()) // 3
    win.geometry(f"+{max(0, x)}+{max(0, y)}")
    ent.focus_set()
    win.grab_set()
    root.wait_window(win)
    return result["v"] or None


def run_gui(initial_zip: Optional[str] = None):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    log_path = setup_file_log()
    cleanup_previous_update()        # the old .exe / .app a self-update left behind
    cfg = load_config()
    added_defaults = merge_default_repos(cfg)
    if added_defaults:
        save_config(cfg)
    repos: List[RepoEntry] = [e for e in (RepoEntry.from_dict(d) for d in cfg["repos"]) if e]
    installed: Dict[str, dict] = {}        # name -> source marker (last device refresh)
    _inv = cfg.get("device_inventory") or {}
    installed.update(_inv.get("dashes") or {})   # last inventory seen on the device, so status shows offline
    installed_seen = {"when": _inv.get("when")}  # ISO time of that inventory; None once live
    device_rows: List[dict] = []
    config_rows: List[dict] = []

    set_process_app_name(APP_NAME)
    if cfg.get("retro_font"):
        # Register before Tk initialises: on macOS, Tk takes its font-family snapshot at startup, so a
        # font registered afterwards is invisible to it even though CoreText knows it.
        _ttf = asset_path(RETRO_FONT_FILE)
        if _ttf:
            register_font(_ttf)
    root = tk.Tk()
    root.title(f"{APP_NAME} v{APP_VERSION}")
    try:
        root.tk.call("tk", "appname", APP_NAME)
    except tk.TclError:
        pass
    if platform.system() == "Darwin":
        # Clicking the Dock icon sends macOS's "reopen" event. Tk doesn't bring a minimised window back
        # by itself (only right-click → window name did), so handle it: restore, raise and focus.
        def _mac_reopen(*_a):
            try:
                if root.state() in ("iconic", "withdrawn"):
                    root.deiconify()
                root.lift()
                root.focus_force()
                restore = getattr(root, "_dialog_restore", None)   # an open prompt comes back with it
                if restore:
                    root.after(50, restore)
            except tk.TclError:
                pass
        try:
            root.createcommand("::tk::mac::ReopenApplication", _mac_reopen)
        except tk.TclError:
            pass
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    # Never insist on more than the screen has: a fixed 960x660 minimum pushed the bottom of the window (and so
    # the tabs' scrollbars and buttons) off small / scaled laptop screens. The tabs scroll when space runs out.
    root.minsize(min(960, int(sw * 0.7)), min(560, int(sh * 0.6)))
    w, h = min(1380, int(sw * 0.88)), min(900, int(sh * 0.86))
    root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(0, (sh - h) // 3)}")   # fallback size if zoom fails

    def maximize():
        for attempt in (lambda: root.state("zoomed"), lambda: root.attributes("-zoomed", True)):
            try:
                attempt()
                return
            except tk.TclError:
                continue
        root.geometry(f"{sw}x{sh - 60}+0+0")   # last resort: fill the screen
    root.after(50, maximize)
    try:
        root.tk.call("tk", "scaling", 1.2)
    except Exception:
        pass
    fonts = apply_theme(root, tk, ttk, retro=bool(cfg.get("retro_font", False)))
    mono = fonts["mono"]
    P = PALETTE
    import tkinter.font as tkfont
    _cell_font = tkfont.Font(family=fonts["ui"][0], size=fonts["ui"][1])
    _head_font = (tkfont.Font(family=fonts["ui"][0], size=fonts["ui"][1]) if fonts["retro"]
                  else tkfont.Font(family=fonts["ui"][0], size=fonts["ui"][1] - 1, weight="bold"))

    def autosize(tree, min_w: int = 60, max_w: int = 900, pad: int = 26):
        """Fit every column to its widest header/cell so nothing is cut off. Columns stay
        user-resizable (no stretch), and the table scrolls horizontally if it must."""
        cols = tree["columns"]
        rows = [tree.item(i, "values") for i in tree.get_children()]
        for idx, c in enumerate(cols):
            widths = [_head_font.measure(tree.heading(c, "text"))]
            widths += [_cell_font.measure(str(v[idx])) for v in rows if idx < len(v)]
            tree.column(c, width=max(min_w, min(max_w, max(widths) + pad)), stretch=False)
        if cols:
            tree.column(cols[-1], stretch=True)   # soak up leftover width so the table fills its panel

    log_q: "queue.Queue[tuple]" = queue.Queue()
    state = {"busy": False}

    # ---------- shell ----------
    outer = ttk.Frame(root, padding=(16, 12, 16, 12), style="Bg.TFrame")
    outer.pack(fill="both", expand=True)
    head = ttk.Frame(outer, style="Bg.TFrame")
    head.pack(fill="x")
    _imgs = {}   # keep PhotoImage refs alive
    icon_png = asset_path("garw_genie_icon.png")
    if icon_png:
        try:
            _imgs["icon"] = tk.PhotoImage(file=str(icon_png))
            root.iconphoto(True, _imgs["icon"])                        # window / dock / taskbar icon
        except tk.TclError:
            pass
    wordmark = asset_path("garw_genie_header.png")
    logo_lbl = None
    if wordmark:
        try:
            _imgs["head"] = tk.PhotoImage(file=str(wordmark))
            logo_lbl = ttk.Label(head, image=_imgs["head"], style="Bg.TLabel")
            logo_lbl.pack(side="left", padx=(0, 12))
        except tk.TclError:
            wordmark = None
    if not wordmark:
        logo_lbl = ttk.Label(head, text=APP_NAME, style="Title.TLabel")
        logo_lbl.pack(side="left")
    ttk.Label(head, text=f"v{APP_VERSION}", style="BgMuted.TLabel").pack(side="left", padx=(0, 0), pady=(9, 0))
    net_pill = ttk.Label(head, text="● Internet", style="Pill.TLabel")
    net_pill.pack(side="left", padx=(16, 6), pady=(6, 0))
    status_pill = ttk.Label(head, text=f"● Looking for GARW device at {HOST} …", style="Pill.TLabel")
    status_pill.pack(side="left", pady=(6, 0))
    head2 = ttk.Frame(outer, style="Bg.TFrame")
    head2.pack(fill="x", pady=(4, 0))
    cred = ttk.Frame(head2, style="Bg.TFrame")
    cred.pack(side="left", padx=(0, 0))
    ttk.Label(cred, text="SSH login", style="BgMuted.TLabel").pack(side="left", padx=(0, 6))
    user_var = tk.StringVar(value=cfg.get("ssh_user") or USERNAME)
    pass_var = tk.StringVar(value=cfg.get("ssh_password") if cfg.get("ssh_password") is not None else PASSWORD)
    user_ent = ttk.Entry(cred, textvariable=user_var, width=10)
    user_ent.pack(side="left")
    ttk.Label(cred, text="/", style="BgMuted.TLabel").pack(side="left", padx=4)
    pass_ent = ttk.Entry(cred, textvariable=pass_var, width=12, show="•")
    pass_ent.pack(side="left")
    show_pw = ttk.Button(cred, text="👁", width=2, takefocus=False,
                         command=lambda: pass_ent.configure(show="" if pass_ent.cget("show") else "•"))
    show_pw.pack(side="left", padx=(4, 0))

    def creds_changed(_e=None):
        u, pw = user_var.get().strip(), pass_var.get()
        if not u:
            user_var.set(cfg.get("ssh_user") or USERNAME)
            return
        if u == cfg.get("ssh_user") and pw == cfg.get("ssh_password"):
            return
        cfg["ssh_user"], cfg["ssh_password"] = u, pw
        apply_credentials(u, pw)
        try:
            save_config(cfg)
        except OSError:
            pass
        log(f"SSH login changed to user '{u}' — reconnecting …")
        mon["auth_failed"] = False
        if mon.get("unit"):
            mon["pending_unit"] = True
    for w in (user_ent, pass_ent):
        w.bind("<Return>", creds_changed)
        w.bind("<FocusOut>", creds_changed)

    wifi = ttk.Frame(head2, style="Bg.TFrame")
    wifi.pack(side="left", padx=(24, 0))
    ttk.Label(wifi, text="GARW Wi-Fi", style="BgMuted.TLabel").pack(side="left", padx=(0, 6))
    ssid_var = tk.StringVar(value=cfg.get("wifi_ssid") or TARGET_SSID)
    wpass_var = tk.StringVar(value=cfg.get("wifi_password") if cfg.get("wifi_password") is not None else WIFI_PASSWORD)
    ssid_ent = ttk.Entry(wifi, textvariable=ssid_var, width=10)
    ssid_ent.pack(side="left")
    ttk.Label(wifi, text="/", style="BgMuted.TLabel").pack(side="left", padx=4)
    wpass_ent = ttk.Entry(wifi, textvariable=wpass_var, width=12, show="•")
    wpass_ent.pack(side="left")
    show_wpw = ttk.Button(wifi, text="👁", width=2, takefocus=False,
                          command=lambda: wpass_ent.configure(show="" if wpass_ent.cget("show") else "•"))
    show_wpw.pack(side="left", padx=(4, 0))
    join_btn = ttk.Button(wifi, text="Join", width=5)
    join_btn.pack(side="left", padx=(6, 0))

    def wifi_changed(_e=None):
        ssid, pw = ssid_var.get().strip(), wpass_var.get()
        if not ssid:
            ssid_var.set(cfg.get("wifi_ssid") or TARGET_SSID)
            return
        if ssid == cfg.get("wifi_ssid") and pw == cfg.get("wifi_password"):
            return
        cfg["wifi_ssid"], cfg["wifi_password"] = ssid, pw
        apply_wifi(ssid, pw)
        try:
            save_config(cfg)
        except OSError:
            pass
        log(f"GARW Wi-Fi set to '{ssid}'.")
    for w in (ssid_ent, wpass_ent):
        w.bind("<Return>", wifi_changed)
        w.bind("<FocusOut>", wifi_changed)

    def do_join_wifi():
        wifi_changed()
        ssid, pw = ssid_var.get().strip(), wpass_var.get()

        def worker():
            log(f"Asking the OS to join Wi-Fi '{ssid}' …")
            ui(set_status, f"● Joining '{ssid}' …", "warn")
            ok, msg = join_wifi(ssid, pw, log=log)
            log(("Joined: " if ok else "Could not join automatically: ") + (msg or ssid))
            if ok:
                ui(set_status, f"● Joined '{ssid}' … waiting for the GARW device", "warn")
                return
            # Fall back: open the OS Wi-Fi picker with the password on the clipboard.
            def fallback(m=msg):
                try:
                    root.clipboard_clear()
                    root.clipboard_append(pw)
                    clip = f"The password ({pw}) is on your clipboard — paste it if asked."
                except tk.TclError:
                    clip = f"Password: {pw}"
                opened = open_wifi_settings()
                set_status(f"● Pick '{ssid}' in the Wi-Fi menu — the GARW device is detected automatically", "warn")
                messagebox.showinfo(
                    APP_NAME,
                    f"Your computer didn't join '{ssid}' by itself.\n\n"
                    + (f"Wi-Fi settings have been opened — choose '{ssid}' there.\n" if opened
                       else f"Choose '{ssid}' from the Wi-Fi menu.\n")
                    + f"{clip}\n\nThe app notices the GARW device on its own once you're connected.\n\n(Details: {m})",
                    parent=root)
            ui(fallback)
        start(worker)
    join_btn.configure(command=do_join_wifi)
    AFTER_CHOICES = ("Restart GARW Binary", "Reboot unit", "Do nothing")
    _after_default = {"restart": 0, "reboot": 1, "none": 2}.get(cfg.get("after_changes"),
                                                                  1 if cfg.get("reboot_after_upload") is False and "after_changes" not in cfg else 0)
    after_var = tk.StringVar(value=AFTER_CHOICES[_after_default])
    after_box = ttk.Combobox(head, textvariable=after_var, values=AFTER_CHOICES, state="readonly", width=17)
    after_box.pack(side="right", pady=(6, 0))
    ttk.Label(head, text="After changes:", style="BgMuted.TLabel").pack(side="right", padx=(0, 6), pady=(8, 0))

    def after_mode() -> str:
        return {"Restart GARW Binary": "restart", "Reboot unit": "reboot", "Do nothing": "none"}[after_var.get()]

    def apply_after(dev):
        """Post-change action for dash add/update/delete."""
        m = after_mode()
        if m == "restart":
            dev.restart_dash_app()
        elif m == "reboot":
            dev.reboot()


    retro_var = tk.BooleanVar(value=bool(cfg.get("retro_font", False)))

    def toggle_retro():
        want = bool(retro_var.get())
        if not messagebox.askyesno(APP_NAME, ("Switch to the 8-bit font" if want else "Switch back to the normal font")
                                   + "?\n\nThe app restarts to apply it.", parent=root):
            retro_var.set(not want)      # declined: put the checkbox back, change nothing
            return
        cfg["retro_font"] = want
        try:
            save_config(cfg)
        except OSError:
            pass
        root.destroy()
        # A frozen app's sys.executable IS the program: re-run it with the same arguments. From source,
        # sys.argv[0] is the script and must be kept. (Passing argv[0] to a frozen app made the new
        # process think its own path was a dash zip.)
        args = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv
        os.execv(sys.executable, [sys.executable] + args)
    ttk.Checkbutton(head, text="8-bit font", variable=retro_var, command=toggle_retro).pack(side="right", padx=(0, 14), pady=(6, 0))

    nb = ttk.Notebook(outer)   # packed after the bottom bar so the log keeps its height
    tab_repo = ttk.Frame(nb, padding=14)
    tab_dev = ttk.Frame(nb, padding=14)
    tab_cfg = ttk.Frame(nb, padding=14)
    tab_fw = ttk.Frame(nb, padding=14)
    tab_assets = ttk.Frame(nb, padding=(14, 8, 14, 8))
    tab_ctl = ttk.Frame(nb, padding=14)
    tab_set = ttk.Frame(nb, padding=14)   # IC7 Settings (the IC7's system settings over Wi-Fi)
    tab_veh = ttk.Frame(nb, padding=14)   # Vehicle Setup (IC7 vehicle.txt over Wi-Fi)
    tab_lap = ttk.Frame(nb, padding=14)
    tab_svc = ttk.Frame(nb, padding=14)   # Service reminders (service.txt on the IC7)
    tab_la = ttk.Frame(nb, padding=14)
    nb.add(tab_repo, text="GitHub repos")
    nb.add(tab_dev, text="Device Dashes")
    nb.add(tab_cfg, text="Dash Settings")
    nb.add(tab_assets, text="Boot & Logo Screens")
    nb.add(tab_fw, text="Firmware / System Info")
    nb.add(tab_ctl, text="Controller")
    nb.add(tab_set, text="IC7 Settings")
    nb.hide(tab_set)   # shown only when the connected IC7 has GET /settings (see settings_tab_state)
    nb.add(tab_veh, text="Vehicle Setup")
    nb.hide(tab_veh)   # shown only when the connected IC7 has the vehicle file (see vehicle_tab_state)
    if _svc is not None:
        nb.add(tab_svc, text="Service")
    # tab_lap (Lap Timer) is hidden until Shift + double-click on the logo (see reveal_lap_tab)

    def fit_tabs(_e=None):
        """Narrow the tab headers' side padding when the window is too narrow for them, so the labels stay
        readable instead of being clipped (ttk squeezes every tab's text otherwise)."""
        try:
            st = ttk.Style()
            f = tkfont.Font(font=st.lookup("TNotebook.Tab", "font") or "TkDefaultFont")
            tabs = list(nb.tabs())
            for t in tabs:
                fit_tabs.full.setdefault(t, nb.tab(t, "text"))
            width = nb.winfo_width()
            if width <= 1 or not tabs:
                return

            def pad_for(texts):
                text_w = sum(f.measure(x) for x in texts)
                return next((p for p in (18, 12, 8, 5, 3) if text_w + 2 * p * len(texts) + 4 <= width), None)
            texts = [fit_tabs.full[t] for t in tabs]
            pad = pad_for(texts)
            if pad is None:
                # still too wide (an 800-pixel screen with every tab showing): short names, so each stays readable
                texts = [TAB_SHORT.get(x, x) for x in texts]
                pad = pad_for(texts) or 3
            for t, x in zip(tabs, texts):
                if nb.tab(t, "text") != x:
                    nb.tab(t, text=x)
            if fit_tabs.pad != pad:
                fit_tabs.pad = pad
                for state_pad in ("padding",):
                    st.configure("TNotebook.Tab", **{state_pad: (pad, 9)})
                st.map("TNotebook.Tab", padding=[("selected", (pad, 9)), ("!selected", (pad, 9))])
        except Exception:                       # cosmetic only
            pass
    fit_tabs.pad = 18
    fit_tabs.full = {}
    TAB_SHORT = {"GitHub repos": "Repos", "Device Dashes": "Dashes", "Dash Settings": "Settings",
                 "Boot & Logo Screens": "Boot & Logo", "Firmware / System Info": "Firmware",
                 "Lap Analysis": "Analysis"}
    nb.bind("<Configure>", fit_tabs, add="+")

    bottom = ttk.Frame(outer, style="Bg.TFrame")
    bottom.pack(fill="x", side="bottom")
    prow_ = ttk.Frame(bottom, style="Bg.TFrame")
    prow_.pack(fill="x", pady=(0, 6))
    progress = ttk.Progressbar(prow_, mode="determinate")
    progress.pack(side="left", fill="x", expand=True)
    logs_btn = ttk.Button(prow_, text="Logs…", width=7, command=lambda: open_folder(LOG_DIR))
    logs_btn.pack(side="right", padx=(8, 0))
    upd_btn = ttk.Button(prow_, text="Check for updates", command=lambda: check_app_update(auto=False))
    upd_btn.pack(side="right", padx=(8, 0))
    log_wrap = ttk.Frame(bottom, style="Bg.TFrame")
    log_wrap.pack(fill="x")
    _sp = {"spacing1": 3, "spacing3": 3} if fonts["retro"] else {}
    log_box = tk.Text(log_wrap, height=(5 if root.winfo_screenheight() >= 1000 else 4),   # keep the tabs roomy; 'Logs…' has it all
                       wrap="word", state="disabled", font=mono,
                      bg=P["field"], fg=P["text"], insertbackground=P["text"],
                      relief="flat", bd=0, padx=10, pady=8, highlightthickness=0, **_sp)
    log_box.pack(side="left", fill="both", expand=True)
    log_sb = ttk.Scrollbar(log_wrap, command=log_box.yview)
    log_sb.pack(side="right", fill="y")
    log_box.configure(yscrollcommand=log_sb.set)
    log_box.tag_configure("err", foreground=P["err"])
    log_box.tag_configure("ok", foreground=P["ok"])
    log_box.tag_configure("warn", foreground=P["warn"])
    log_box.tag_configure("muted", foreground=P["muted"])
    # The log can be hidden to give the tabs the room (small screens); the latest line stays visible underneath
    # the progress bar, and 'Logs…' still opens the full log file. The choice is remembered.
    log_tail = ttk.Label(bottom, style="BgMuted.TLabel", text="", anchor="w")

    def set_log_hidden(hidden: bool):
        if hidden:
            log_wrap.pack_forget()
            log_tail.pack(fill="x", padx=(2, 0), pady=(0, 2))
        else:
            log_tail.pack_forget()
            log_wrap.pack(fill="x")
            log_box.see("end")
        log_toggle_btn.configure(text="Show log" if hidden else "Hide log")
        if bool(cfg.get("log_hidden")) != hidden:
            cfg["log_hidden"] = hidden
            try:
                save_config(cfg)
            except OSError:
                pass
    log_toggle_btn = ttk.Button(prow_, text="Hide log", width=9,
                                command=lambda: set_log_hidden(log_wrap.winfo_manager() == "pack"))
    log_toggle_btn.pack(side="right", padx=(8, 0))
    if cfg.get("log_hidden"):
        set_log_hidden(True)
    nb.pack(fill="both", expand=True, pady=(12, 8))

    def set_status(text: str, tone: str = "muted"):
        colour = {"ok": P["ok"], "err": P["err"], "warn": P["warn"]}.get(tone, P["muted"])
        status_pill.configure(text=text, foreground=colour)

    def set_net(online: bool, ssid: Optional[str] = None):
        via = f"  ·  {ssid}" if (online and ssid and ssid != TARGET_SSID) else ""
        net_pill.configure(text=("● Internet" + via) if online else "● No internet",
                           foreground=P["ok"] if online else P["muted"])

    # ---------- connection monitor ----------
    # Polls Wi-Fi SSID, the unit and the internet in the background. When the
    # unit first becomes reachable (you joined GARW), every tab is refreshed from
    # it automatically; when the internet first appears and repos are tracked,
    # GitHub is checked and the cache filled.
    mon = {"unit": None, "net": None, "ssid": None, "tick": 0, "pending_unit": False, "pending_net": False}
    MONITOR_MS = 4000

    DEVICE_TABS = (tab_dev, tab_cfg, tab_assets, tab_fw, tab_ctl)   # Lap Timer stays open: track editing needs no device

    def on_tab_click(e):
        try:
            idx = nb.index(f"@{e.x},{e.y}")
        except tk.TclError:
            return
        tab_id = nb.tabs()[idx]
        if str(nb.tab(tab_id, "state")) != "disabled":
            return
        name = nb.tab(tab_id, "text")
        if paramiko is None:
            show_tip(e.x_root, e.y_root + 18, PARAMIKO_HINT)
            return
        where = mon.get("ssid")
        on_wifi = f" (you're on '{where}')" if where and where != TARGET_SSID else ""
        show_tip(e.x_root, e.y_root + 18,
                 f"{name} needs the GARW device — join Wi-Fi '{TARGET_SSID}'{on_wifi}. Unlocks automatically.")
        blink(lock_hint)
        return "break"
    nb.bind("<Button-1>", on_tab_click, add="+")

    tip = {"win": None, "job": None}

    def show_tip(x: int, y: int, text: str, ms: int = 2600):
        hide_tip()
        w = tk.Toplevel(root)
        w.overrideredirect(True)
        try:
            w.attributes("-topmost", True)
        except tk.TclError:
            pass
        w.configure(bg=P["warn"])
        tk.Label(w, text=text, bg=P["warn"], fg="#111318", font=fonts["ui"], padx=10, pady=6,
                 wraplength=420, justify="left").pack()
        w.update_idletasks()
        x = min(x, root.winfo_screenwidth() - w.winfo_reqwidth() - 8)
        w.geometry(f"+{x}+{y}")
        tip["win"] = w
        tip["job"] = root.after(ms, hide_tip)

    def hide_tip():
        if tip["job"]:
            root.after_cancel(tip["job"])
            tip["job"] = None
        if tip["win"] is not None:
            try:
                tip["win"].destroy()
            except tk.TclError:
                pass
            tip["win"] = None

    def blink(widget, times: int = 6, ms: int = 180):
        styles = ["Err.TLabel", "Warn.TLabel"]

        def step(i=0):
            if i >= times or not widget.winfo_exists():
                widget.configure(style="Warn.TLabel")
                return
            widget.configure(style=styles[i % 2])
            root.after(ms, step, i + 1)
        step()

    PARAMIKO_HINT = ("The SSH library 'paramiko' is not installed, so nothing can talk to the GARW device. "
                     "Install it with:   pip install paramiko   — then restart GARW Genie.")
    DEBUG_HINT = ("Debug mode: tabs unlocked without the GARW device (click the logo 4× again to turn it off). "
                  "Anything that talks to the device will fail until it answers.")
    debug = {"unlocked": False, "clicks": [], "flash": None}

    def set_device_tabs(enabled: bool):
        connected = bool(enabled)
        if paramiko is None:
            enabled = False   # hard lock: without SSH no device feature can work, whatever the monitor says
        elif debug["unlocked"]:
            enabled = True    # hidden debug unlock (4 clicks on the logo) — look around without the device
        was = nb.select()               # read before disabling: Tk moves the selection off a tab it disables
        for t in DEVICE_TABS:
            nb.tab(t, state="normal" if enabled else "disabled")
        settings_tab_state(enabled)
        vehicle_tab_state(enabled)
        # Once the unit answers, the SSH login / GARW Wi-Fi / Join controls are greyed out —
        # changing them mid-session would only break a working connection.
        for w in (user_ent, pass_ent, show_pw, ssid_ent, wpass_ent, show_wpw, join_btn):
            w.configure(state="disabled" if connected else "normal")
        # Only move off a tab that has just been locked. Repo, Lap Timer and Lap Analysis work without
        # the unit, so a Wi-Fi blip (e.g. while a file dialog is open) must not yank you off them.
        if not enabled and was in {str(t) for t in DEVICE_TABS}:
            nb.select(tab_repo)
        lock_hint.configure(text=(PARAMIKO_HINT if paramiko is None else
                                  DEBUG_HINT if (debug["unlocked"] and not connected) else
                                  "" if enabled else
                                  f"The other tabs unlock automatically once the GARW device answers at {HOST} — join Wi-Fi '{TARGET_SSID}'."))
        repaint_tabs()

    def repaint_tabs():
        """Draw tab changes now. macOS Tk can leave a notebook's new tab states (and a newly shown page)
        unpainted until the next mouse movement or window event, which looks like the app hanging."""
        try:
            nb.update_idletasks()
        except tk.TclError:
            pass

    def logo_clicked(e=None):
        """Hidden: 4 clicks on the logo within 2 s toggles debug mode (tabs usable with no device)."""
        if e is not None and (getattr(e, "state", 0) & 0x1):   # Shift held → that's the Lap Timer gesture
            return
        now = time.monotonic()
        debug["clicks"] = [t for t in debug["clicks"] if now - t < 2.0] + [now]
        if len(debug["clicks"]) < 4:
            return
        debug["clicks"] = []
        debug["unlocked"] = not debug["unlocked"]
        log(("DEBUG MODE ON — device tabs unlocked without the GARW device." if debug["unlocked"]
             else "Debug mode off — tabs follow the device again."))
        set_device_tabs(bool(mon.get("unit")))
        set_buttons()
        if debug["unlocked"] and not mon.get("unit"):
            set_status(f"● Debug mode  ·  tabs unlocked  ·  GARW device not connected", "warn")
        elif not mon.get("unit"):
            set_status(f"● GARW offline", "muted")
        blink(lock_hint)   # draw the eye to the hint line that now explains the mode
    logo_lbl.bind("<Button-1>", logo_clicked)

    def reveal_lap_tab(_e=None):
        """Hidden: Shift + double-click on the logo shows the Lap Timer tab (early-access feature)."""
        if str(tab_lap) in nb.tabs():
            nb.select(tab_lap)
            return "break"
        nb.add(tab_lap, text="Lap Timer")
        nb.add(tab_la, text="Lap Analysis")
        fit_tabs()
        nb.select(tab_lap)
        repaint_tabs()
        log("Lap Timer and Lap Analysis tabs revealed (Shift + double-click on the logo).")
        debug["clicks"] = []   # don't let the double-click also count towards the 4-click debug toggle
        return "break"
    logo_lbl.bind("<Shift-Double-Button-1>", reveal_lap_tab)
    logo_lbl.configure(cursor="hand2")

    # ---------- self-update (GitHub releases of APP_REPO) ----------
    #: checking — a check is running; dialog — the "Update available" window is open; installing — an update
    #: is downloading / being installed. Only one of these at a time: a second check (the automatic one, which
    #: fires when the internet first answers, or another click) must not pop the dialog up again mid-download.
    update_state = {"checking": False, "dialog": None, "installing": False}

    def check_app_update(auto: bool):
        """Look for a newer release. Automatic checks (once per launch, when the internet first answers) stay
        quiet unless there is something new that hasn't been skipped or put off with 'Later'."""
        mon["update_checked"] = True        # a manual check counts: no automatic one later in this launch
        if update_state["installing"]:
            if not auto:
                messagebox.showinfo(APP_NAME, "An update is already downloading — GARW Genie restarts when it's done.",
                                    parent=root)
            return
        dlg = update_state["dialog"]
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    if not auto:
                        dlg.lift()
                        dlg.focus_force()
                    return
            except tk.TclError:
                pass
            update_state["dialog"] = None
        if update_state["checking"]:
            return
        update_state["checking"] = True
        if not auto:
            log("Checking for a newer GARW Genie …")

        def worker():
            try:
                rel = latest_app_release(cfg.get("github_token", ""))
                if rel is None:
                    FILE_LOG.info("update check: no published release in %s", APP_REPO)
                    if auto:
                        log(f"Update check: no published release found on GitHub ({APP_REPO}).")
                    if not auto:
                        msg = (f"No published GARW Genie release was found on GitHub ({APP_REPO}). If that repo is "
                               "private, add a GitHub token (GitHub repos tab → GitHub token…) that can read it.")
                        log(msg)
                        ui(lambda: messagebox.showinfo(APP_NAME, msg, parent=root))
                    return
                if not is_newer_version(rel["tag"]):
                    FILE_LOG.info("update check: latest %s, running %s", rel["tag"], APP_VERSION)
                    ui(lambda: update_state["installing"] or upd_btn.configure(text="Check for updates", style="TButton"))
                    if auto:
                        log(f"Update check: v{APP_VERSION} is the latest version.")
                    if not auto:
                        log(f"GARW Genie v{APP_VERSION} is the latest version.")
                        ui(lambda: messagebox.showinfo(APP_NAME, f"You're on the latest version (v{APP_VERSION}).", parent=root))
                    return
                # 'Later' puts off only the version it was pressed for: a newer release pops up straight away.
                # (A snooze saved by an older build has no version: it still counts, for at most its 24 h.)
                snoozed = (time.time() < float(cfg.get("update_later_until") or 0)
                           and cfg.get("update_later_tag", rel["tag"]) == rel["tag"])
                if auto and (cfg.get("update_skip") == rel["tag"] or snoozed):
                    FILE_LOG.info("update %s available; not prompting (skipped or later)", rel["tag"])
                    if cfg.get("update_skip") == rel["tag"]:
                        why = "you chose to skip this version"
                    else:
                        until = datetime.fromtimestamp(float(cfg.get("update_later_until") or 0))
                        why = f"you chose 'Later' — it asks again after {until:%a %H:%M}"
                    if cfg.get("update_skip") == rel["tag"]:
                        log(f"Update check: {rel['tag']} is available ({why}) — 'Check for updates' installs it.")
                    else:
                        log(f"Update check: {rel['tag']} is available ({why}). Press 'Update to {rel['tag']}…' "
                            "(bottom right) to install it now.")
                        ui(mark_update_available, rel["tag"])
                    return
                log(f"GARW Genie {rel['tag']} is available (this is v{APP_VERSION}).")
                ui(show_update_dialog, rel)
                return
            except Exception as e:
                FILE_LOG.warning("update check failed: %s", e)
                if auto:
                    log(f"Update check: couldn't reach GitHub — {str(e).splitlines()[0]}")
                if not auto:
                    log(f"WARNING: update check failed — {e}")
                    why = str(e)                # `e` is unbound by the time the lambda runs
                    ui(lambda: messagebox.showerror(APP_NAME, f"Couldn't check for updates:\n{why}", parent=root))
            finally:
                update_state["checking"] = False
        threading.Thread(target=worker, daemon=True).start()

    def mark_update_available(tag: str):
        """A newer version is known but not installed: say so on the button itself, so it's seen without
        reading the log. The button still runs a fresh check, which brings up the update window."""
        if not update_state["installing"]:
            upd_btn.configure(text=f"Update to {tag}…", style="Accent.TButton")

    def show_update_dialog(rel: dict):
        if update_state["installing"] or (update_state["dialog"] is not None and update_state["dialog"].winfo_exists()):
            return                          # one dialog at a time, and none once an update is under way
        target, asset = running_app_path(), pick_update_asset(rel["assets"])
        can_install = target is not None and asset is not None
        win = tk.Toplevel(root)
        update_state["dialog"] = win
        win.bind("<Destroy>", lambda e: e.widget is win and update_state.update(dialog=None), add="+")
        win.title("Update available")
        win.configure(bg=P["panel"])
        win.transient(root)
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"{APP_NAME} {rel['tag']} is available",
                  font=(fonts["ui"][0], fonts["ui"][1] + 3, "bold")).pack(anchor="w")
        ttk.Label(frm, style="Muted.TLabel", text=f"You have v{APP_VERSION}.").pack(anchor="w", pady=(2, 8))
        if rel["notes"]:
            notes = tk.Text(frm, height=10, width=70, wrap="word", font=mono, bg=P["field"], fg=P["text"],
                            relief="flat", bd=0, padx=8, pady=6, highlightthickness=0)
            notes.insert("1.0", rel["notes"][:6000])
            notes.configure(state="disabled")
            notes.pack(fill="both", pady=(0, 8))
        how = ("Update now downloads it, replaces this copy and restarts GARW Genie." if can_install else
               "This copy can't update itself (" + ("it's running from the Python source" if target is None
               else "no download for this computer in the release") + ") — the release page opens instead.")
        ttk.Label(frm, style="Muted.TLabel", wraplength=520, justify="left", text=how).pack(anchor="w")
        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(12, 0))

        def later():
            cfg["update_later_until"] = time.time() + 24 * 3600
            cfg["update_later_tag"] = rel["tag"]
            save_config(cfg)
            log(f"GARW Genie {rel['tag']}: 'Later' — the automatic check asks again in 24 h; "
                f"'Update to {rel['tag']}…' installs it any time.")
            mark_update_available(rel["tag"])
            win.destroy()

        def close():
            # closing the window isn't a decision: no 24 h snooze — it asks again next launch
            mark_update_available(rel["tag"])
            win.destroy()

        def skip():
            cfg["update_skip"] = rel["tag"]
            save_config(cfg)
            log(f"Skipping GARW Genie {rel['tag']} — 'Check for updates' still offers it.")
            win.destroy()

        def go():
            win.destroy()
            do_app_update(rel)
        ttk.Button(row, text="Skip this version", command=skip).pack(side="left")
        ttk.Button(row, text="Update now" if can_install else "Open release page", style="Accent.TButton",
                   command=go).pack(side="right")
        ttk.Button(row, text="Later", command=later).pack(side="right", padx=(0, 8))
        win.bind("<Escape>", lambda e: close())
        win.protocol("WM_DELETE_WINDOW", close)
        win.update_idletasks()
        x = root.winfo_rootx() + max(0, (root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - win.winfo_reqheight()) // 3)
        win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()

    def open_release_page(rel: dict):
        import webbrowser
        webbrowser.open(rel["url"])
        log(f"Opened the release page: {rel['url']}")

    def do_app_update(rel: dict):
        target, asset = running_app_path(), pick_update_asset(rel["assets"])
        if target is None or asset is None:
            open_release_page(rel)
            return
        if state["busy"]:
            messagebox.showinfo(APP_NAME, "Wait for the current job to finish, then press 'Check for updates'.", parent=root)
            return
        windows = platform.system() == "Windows"
        update_state["installing"] = True
        upd_btn.configure(state="disabled", text="Updating…")

        def not_installing():
            update_state["installing"] = False
            upd_btn.configure(state="normal", text="Check for updates", style="TButton")

        def worker():
            log("=" * 60)
            log(f"UPDATE to {rel['tag']}: downloading {asset['name']} ({asset['size'] / 1e6:.0f} MB) …")
            # Windows: download beside the .exe so the swap is a rename on the same disk
            work = target.parent if windows else Path(tempfile.mkdtemp(prefix="garw_genie_update_"))
            dest = (target.with_name(target.name + ".new") if windows else work / asset["name"])
            try:
                download_release_asset(asset, dest, cfg.get("github_token", ""),
                                       progress=lambda f: set_progress(int(f * 1000), 1000))
                log("Downloaded. Installing …")
                if windows:
                    swap_windows_exe(target, dest)
                else:
                    swap_macos_app(target, dest)
            except (PermissionError, OSError, RuntimeError, GitHubError) as e:
                for leftover in (dest, Path(str(dest) + ".part")):
                    try:
                        leftover.unlink()
                    except Exception:
                        pass
                log(f"ERROR: the update couldn't be installed here — {e}")
                why = str(e)                    # `e` is unbound once the except block ends; the lambda runs later
                ui(not_installing)
                ui(lambda: (messagebox.showerror(
                    APP_NAME, f"The update couldn't be installed automatically:\n{why}\n\n"
                              "The release page will open so you can download it yourself.", parent=root),
                    open_release_page(rel)))
                return
            finally:
                if not windows:
                    shutil.rmtree(work, ignore_errors=True)
            log(f"Installed {rel['tag']} — restarting GARW Genie …")
            ui(relaunch_after_update, target)

        def guarded():
            try:
                worker()
            except BaseException:
                ui(not_installing)          # anything unexpected: let a later check try again
                raise
        start(guarded)

    def relaunch_after_update(target: Path):
        try:
            if platform.system() == "Windows":
                env = dict(os.environ)
                env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"     # a fresh copy, not this one's unpack folder
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 1                           # SW_SHOWNORMAL (see the Lap Analysis launch)
                subprocess.Popen([str(target)], env=env, startupinfo=si, close_fds=True,
                                 creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            else:
                subprocess.Popen(["open", "-n", str(target)])
        except Exception as e:
            messagebox.showinfo(APP_NAME, f"The update is installed. Start GARW Genie again to use it.\n({e})", parent=root)
        root.after(400, lambda: (root.destroy(), os._exit(0)))

    def monitor_apply(ssid, unit, net):
        first = mon["unit"] is None
        if first or bool(unit) != bool(mon["unit"]):
            set_device_tabs(bool(unit))
            if not unit and mon["unit"]:   # just dropped off: what we hold is now "last seen"
                installed_seen["when"] = (cfg.get("device_inventory") or {}).get("when")
                ui(fill_repo_tree)
        unit_up = unit and not mon["unit"]
        net_up = net and not mon["net"]
        mon.update(ssid=ssid, unit=unit, net=net)
        set_net(net, ssid)
        # once per launch, as soon as there is internet (on GARW Wi-Fi that's when you're back on a normal network)
        if (net_up or (first and net)) and not mon.get("update_checked"):
            mon["update_checked"] = True
            check_app_update(auto=True)
        if paramiko is None:
            set_status("● paramiko missing — run: pip install paramiko, then restart", "err")
            return
        if unit:
            if first or unit_up:
                set_status(f"● GARW live  ·  {HOST}", "ok")
        else:
            where = f"on '{ssid}'" if ssid and ssid != TARGET_SSID else (f"not on Wi-Fi '{TARGET_SSID}'" if not ssid else "unit not answering")
            set_status(f"● Debug mode  ·  GARW offline  ·  {where}" if debug["unlocked"] else f"● GARW offline  ·  {where}",
                       "warn" if debug["unlocked"] else "muted")
        if mon.get("auth_failed") and unit:
            return   # wrong login: wait for the user to change credentials rather than retrying every tick
        if unit_up or (first and unit):
            log(f"GARW device detected at {HOST}" + (f" (Wi-Fi '{ssid}')" if ssid else "") + " — refreshing all tabs …")
            mon["pending_unit"] = True
            settings_tab_probe()
            vehicle_tab_probe()
        if (net_up or (first and net)) and repos:
            # Automatic GitHub check only on the very first launch (no repo has ever been checked).
            # After that, the 'Refresh repos' button is the only thing that talks to GitHub.
            if not any(r.last_checked for r in repos) and not mon.get("first_check_done"):
                mon["first_check_done"] = True
                mon["pending_net"] = True
        # run whatever is pending when the UI is free (one job at a time)
        if not state["busy"]:
            if mon["pending_unit"]:
                mon["pending_unit"] = False
                auto_refresh_all()
            elif mon["pending_net"]:
                mon["pending_net"] = False
                # Re-evaluate now: if the user pressed 'Refresh repos' while this was queued, skip it.
                if not any(r.last_checked for r in repos):
                    log("First launch — fetching the dashes from GitHub once. From now on use 'Refresh repos'.")
                    check_repos(auto=True)

    def monitor_tick():
        mon["tick"] += 1
        want_net = mon["tick"] % 5 == 1  # internet every ~20 s, unit + SSID every tick

        def worker():
            ssid = current_ssid()
            unit = unit_reachable(timeout=1.5)
            if unit and (not ssid or "redacted" in ssid.lower()):
                ssid = TARGET_SSID   # the unit only exists on GARW, so that is where we are
            net = internet_reachable(1.5) if want_net or mon["net"] is None else mon["net"]
            log_q.put(("call", (monitor_apply, (ssid, unit, net))))
        threading.Thread(target=worker, daemon=True).start()
        root.after(MONITOR_MS, monitor_tick)

    def auto_refresh_all():
        def worker():
            try:
                with IC7Device(log, confirm) as dev:
                    version = dev.check_version()
                    refresh_installed(dev)
                    refresh_configs(dev)
                    asset_refresh_status(dev)
                    info = dev.system_info()
                ui(fill_sys_tree, info)
                ui(set_status, f"● GARW live  ·  {HOST}  ·  firmware " + (f"v{version:g}" if version else "v5+"), "ok")
                log("All tabs refreshed from the unit.")
                odo = unit_odometer(HOST)                        # IC7 6.13+: GET /settings → info.odometer_km
                if odo is not None and "unit_odo" in svc_hooks:
                    ui(lambda: svc_hooks["unit_odo"](odo))
                ui(lambda: svc_hooks.get("on_connect", lambda: svc_offer_dash("connected"))())
            except AuthFailed as e:
                mon["auth_failed"] = True
                log(f"ERROR: {e}")
                ui(set_status, f"● GARW found  ·  login failed for '{USERNAME}'", "err")
                ui(lambda m=str(e): messagebox.showerror(APP_NAME, m, parent=root))
                return
            except RuntimeError as e:
                # e.g. a v4 unit: still show what we can (system info works on any layout)
                log(f"GARW device reachable but: {e}")
                layout = None
                try:
                    with IC7Device(log, confirm) as dev:
                        layout = dev.detect_layout()
                        ui(fill_sys_tree, dev.system_info())
                        if layout == "v4":
                            asset_refresh_status(dev)   # boot/welcome/ignition-off files work on v4 too
                except Exception:
                    pass
                if layout == "v4":
                    ui(set_status, f"● GARW live  ·  {HOST}  ·  v4 firmware — dashes need v5, update it on the Firmware tab", "warn")
                    log("Dash and settings features are unavailable on v4. The Firmware / System Info tab and "
                        "Boot & Logo Screens still work — use 'Install firmware…' there with the v4→v5 package.")
                else:
                    ui(set_status, f"● GARW live  ·  {HOST}  ·  needs attention (see log)", "warn")
        start(worker)

    # ---------- helpers ----------
    def log(msg: str):
        log_q.put(("log", msg))
        lvl = logging.ERROR if msg.startswith(("ERROR", "Validation failed")) else \
              logging.WARNING if msg.startswith("WARNING") or "cancelled" in msg else logging.INFO
        FILE_LOG.log(lvl, msg)

    def set_progress(done, total):
        log_q.put(("progress", (done, total)))

    def ui(fn, *a):
        """Run fn(*a) on the Tk thread."""
        log_q.put(("call", (fn, a)))

    def pump():
        try:
            while True:
                kind, payload = log_q.get_nowait()
                if kind == "log":
                    tag = ("err" if payload.startswith(("ERROR", "Validation failed")) or " not reachable" in payload
                           else "warn" if payload.startswith(("WARNING", "  warning")) or "cancelled" in payload
                           else "ok" if payload.startswith(("Done", "Connected", "Uploaded", "All ", "Deleted", "Downloaded", "Installed", "Connection test OK"))
                           else "muted" if payload.startswith(("  [", "  note", "Checking", "Settings:", "=")) else "")
                    log_tail.configure(text=payload.splitlines()[0][:220] if payload.strip() else log_tail.cget("text"),
                                       style={"err": "BgErr.TLabel", "warn": "BgWarn.TLabel", "ok": "BgOk.TLabel"}.get(tag, "BgMuted.TLabel"))
                    log_box.configure(state="normal")
                    log_box.insert("end", payload + "\n", tag)
                    log_box.see("end")
                    log_box.configure(state="disabled")
                elif kind == "progress":
                    done, total = payload
                    if state.get("marquee"):
                        progress.stop()
                        progress.configure(mode="determinate")
                        state["marquee"] = False
                    progress["maximum"] = max(total, 1)
                    progress["value"] = done
                elif kind == "call":
                    fn, a = payload
                    try:
                        fn(*a)
                    except Exception as e:           # one failed update mustn't stop the pump (and every later one)
                        FILE_LOG.exception("UI update %s failed", getattr(fn, "__name__", fn))
                        log_q.put(("log", f"WARNING: a screen update failed ({type(e).__name__}: {e}) — see the log file."))
                elif kind == "done":
                    state["busy"] = False
                    if state.get("marquee"):
                        progress.stop()
                        state["marquee"] = False
                    progress.configure(mode="determinate", maximum=100, value=0)
                    root.configure(cursor="")
                    set_buttons()
        except queue.Empty:
            pass
        finally:
            root.after(60, pump)

    def confirm(title, message) -> bool:
        result = {}
        ev = threading.Event()

        def ask():
            result["ok"] = messagebox.askyesno(title, message, parent=root)
            ev.set()
        root.after(0, ask)
        ev.wait()
        return result["ok"]

    def start(worker, reset_progress=True):
        if state["busy"]:
            return
        state["busy"] = True
        if reset_progress:
            # Marquee until the job reports real progress, so a press is visibly "working"
            # even while it waits on DNS / SSH / GitHub.
            # A previous determinate job leaves `maximum` at its file count (e.g. 3); in
            # indeterminate mode Tk bounces the slider over 0..maximum, so reset it or the
            # marquee flickers across the whole bar every few milliseconds.
            progress.stop()
            progress.configure(mode="indeterminate", maximum=100, value=0)
            progress.start(40)
            state["marquee"] = True
        root.configure(cursor="watch")
        set_buttons()

        def wrapped():
            try:
                worker()
            except UploadAborted as e:
                log(str(e))
            except Exception as e:
                msg = str(e)
                log(f"ERROR: {msg}")
                ui(lambda m=msg: messagebox.showerror(APP_NAME, m, parent=root))
            finally:
                log_q.put(("done", None))
        threading.Thread(target=wrapped, daemon=True).start()

    def persist():
        cfg["repos"] = [r.to_dict() for r in repos]
        cfg["after_changes"] = after_mode()
        try:
            save_config(cfg)
        except OSError as e:
            log(f"Could not save settings: {e}")

    def refresh_installed(dev: IC7Device):
        """Refresh the device inventory (called from worker threads)."""
        rows = dev.list_dashes()
        # same order the screen indices use: sorted folders, then sorted .enc add-ons (case-insensitive)
        order = {n: i for i, n in enumerate(library_order(rows))}
        rows.sort(key=lambda r: order[r["name"]])
        device_rows[:] = rows
        installed.clear()
        installed.update({r["name"]: r["source"] for r in rows})
        try:
            active_state["indices"], active_state["lines"], active_state["format"] = dev.read_enabled_screens()
        except Exception as e:
            log(f"Could not read {SCREEN_ENABLED_FILE}: {e}")
        if _lt:
            try:
                lap_refresh_presence(dev)
            except Exception:
                pass
        dev_png_cache.clear()
        installed_seen["when"] = None
        cfg["device_inventory"] = {"when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                   "dashes": dict(installed)}
        try:
            save_config(cfg)
        except OSError:
            pass
        ui(fill_device_tree)
        ui(fill_repo_tree)
        return rows

    def known_online() -> bool:
        """Internet state from the monitor if it has one; a bounded probe otherwise."""
        return mon["net"] if mon["net"] is not None else internet_reachable(1.5)

    def gui_preflight() -> bool:
        ok = preflight(log, ssid=mon["ssid"] if mon["unit"] is not None else None)
        if not ok:
            ui(set_status, f"● GARW offline  ·  join Wi-Fi '{TARGET_SSID}'", "err")
        return ok


    # ---------------------------------------------------------------- Service reminders tab
    # The car's service items (oil, brake fluid, tires…), when each was last done and how often it's due. Kept here
    # (~/.garw_genie/service.txt) and on the IC7 as /opt/IC7/service.txt, which the firmware reads at ignition-on to
    # warn by odometer when an item is due (see service.py). The IC7 has no clock, so the date rules (e.g. oil every 6
    # months whatever the mileage) are checked here in Genie only.
    SVC_LOCAL = CONFIG_DIR / "service.txt"
    SVC_COLS = ("item", "details", "last_odo", "last_date", "every", "next", "status")
    SVC_HEAD = {"item": "Item", "details": "Details", "last_odo": "Last done (odo)", "last_date": "Last done (date)",
                "every": "Every", "next": "Next due", "status": "Status"}
    SVC_HIST_LOCAL = CONFIG_DIR / "service_history.txt"
    svc = {"units": "mi", "items": [], "synced": cfg.get("service_synced", ""), "history": [],
           "hist_synced": cfg.get("service_hist_synced", ""),     # the history as the unit last had it
           # history entries removed here: kept out when the GARW's copy is merged back in
           "removed": set(cfg.get("service_history_removed", []))}

    def hist_key(e) -> str:
        return f"{e.when.isoformat()}|{e.odo}|{e.item}|{e.note}"

    def hist_removed(e) -> bool:
        """Removed here on purpose — the same service (date, odometer, item), whatever its note."""
        k = f"{e.when.isoformat()}|{e.odo}|{e.item}|"
        return any(r.startswith(k) for r in svc["removed"])

    def svc_forget_removed(e) -> None:
        k = f"{e.when.isoformat()}|{e.odo}|{e.item}|"
        svc["removed"] = {r for r in svc["removed"] if not r.startswith(k)}

    def svc_save_removed() -> None:
        cfg["service_history_removed"] = sorted(svc["removed"])
        try:
            save_config(cfg)
        except OSError:
            pass

    def svc_save_history():
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            SVC_HIST_LOCAL.write_text(_svc.format_history(svc["units"], svc["history"]), encoding="utf-8")
        except OSError as e:
            log(f"WARNING: couldn't save the service history here: {e}")

    def svc_load_history():
        try:
            u, entries = _svc.parse_history(SVC_HIST_LOCAL.read_text(encoding="utf-8"))
            svc["history"] = _svc.convert_history(entries, u, svc["units"])
        except OSError:
            pass

    def svc_record(entry):
        """Add one service to the history (kept for good, here and — on Save to GARW — on the unit)."""
        svc["history"] = _svc.merge_history(svc["history"], [entry])
        if hist_removed(entry):
            svc_forget_removed(entry)
            svc_save_removed()
        svc_save_history()

    def svc_seed_history() -> int:
        """Each item's last service in the history too: lists made before the history existed (or read from a GARW)
        have last-done dates the history never saw. Not for an entry removed here on purpose. Returns how many."""
        have = {(e.item, e.when, e.odo) for e in svc["history"]}
        new = [_svc.HistoryEntry(when=it.done_date, odo=it.done_odo, item=it.name)
               for it in svc["items"] if it.done_date is not None and (it.name, it.done_date, it.done_odo) not in have]
        new = [e for e in new if not hist_removed(e)]
        if new:
            svc["history"] = _svc.merge_history(svc["history"], new)
            svc_save_history()
        return len(new)

    def svc_merge_duplicates() -> None:
        """The same item more than once (added again instead of Done today): keep its latest service only; the
        older ones stay in the history."""
        svc["items"], merged = _svc.merge_duplicates(svc["items"])
        if merged:
            svc_save_local()
            log("Service: " + ", ".join(f"'{n}'" for n in merged) + " was in the list more than once — kept the "
                "latest service; the older ones are in its history. Use Done today to record a new one.")

    SERVICE_DASH = "ServiceDash"
    svc_hooks = {}                    # filled by the Service tab (absent when service.py isn't there)

    def svc_offer_dash(why: str = "connected") -> None:
        """With service items in the list and the GARW connected, offer once per launch to install the bundled
        ServiceDash screen if the unit doesn't have it ('Don't ask again' stops it for good)."""
        if (not svc["items"] or cfg.get("service_dash_offer") == "never" or svc.get("dash_offered")
                or not mon.get("unit")):
            return
        if SERVICE_DASH in installed:
            return
        if bundled_dash_dir(SERVICE_DASH) is None:
            if not svc.get("dash_missing_logged"):
                svc["dash_missing_logged"] = True
                log("Service: ServiceDash isn't included in this copy of GARW Genie, so it can't be offered — "
                    "update GARW Genie, or install ServiceDash.zip with Device Dashes → Install from .zip/.enc….")
            return
        if state["busy"]:                        # after whatever is running now (e.g. reading the unit)
            root.after(800, lambda: svc_offer_dash(why))
            return
        svc["dash_offered"] = True
        dlg = tk.Toplevel(root)
        dlg.title("Install ServiceDash?")
        dlg.configure(bg=P["bg"])
        dlg.transient(root)
        frm = ttk.Frame(dlg, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Show your service reminders on the IC7?").pack(anchor="w")
        ttk.Label(frm, wraplength=460, justify="left",
                  text=f"You have {len(svc['items'])} service item{'s' if len(svc['items']) != 1 else ''} in GARW Genie. "
                       "ServiceDash is a dash screen that lists them on the unit, most urgent first: overdue (red), "
                       "due soon (amber) or OK by the odometer, and the month date-based items are due.\n\n"
                       f"It installs like any other dash, into {LIBRARY_DIR}/{SERVICE_DASH}.").pack(anchor="w", pady=(8, 0))
        out = {"v": None}

        def pick(v):
            out["v"] = v
            dlg.destroy()
        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(14, 0))
        ttk.Button(btns, text="Don't ask again", command=lambda: pick("never")).pack(side="left")
        ttk.Button(btns, text="Not now", command=lambda: pick("later")).pack(side="right")
        ttk.Button(btns, text="Install ServiceDash", style="Accent.TButton",
                   command=lambda: pick("install")).pack(side="right", padx=(0, 6))
        dlg.bind("<Escape>", lambda _e: pick("later"))
        dlg.grab_set()
        dlg.wait_window()
        if out["v"] == "never":
            cfg["service_dash_offer"] = "never"
            save_config(cfg)
            log("Service: won't offer ServiceDash again (it's still in GARW Genie: Device Dashes → Install "
                "from .zip/.enc… works with any copy).")
        elif out["v"] == "install":
            svc_install_dash()

    def svc_install_dash_manual() -> None:
        """The Service tab's button: install (or reinstall) the bundled ServiceDash whenever the user wants."""
        if state["busy"]:
            messagebox.showinfo(APP_NAME, "Wait for the current job to finish, then try again.", parent=root)
            return
        if not mon.get("unit"):
            messagebox.showinfo(APP_NAME, f"Connect to the GARW first (join Wi-Fi '{TARGET_SSID}'), then install "
                                          "ServiceDash.", parent=root)
            return
        if bundled_dash_dir(SERVICE_DASH) is None:
            messagebox.showerror(APP_NAME, "ServiceDash isn't included in this copy of GARW Genie. Update GARW Genie, "
                                           "or install ServiceDash.zip with Device Dashes → Install from .zip/.enc….",
                                 parent=root)
            return
        if SERVICE_DASH in installed:
            if not messagebox.askyesno(APP_NAME, "ServiceDash is already on the GARW. Reinstall it with the copy in "
                                                 "this GARW Genie?", parent=root):
                return
        elif not messagebox.askyesno(APP_NAME, f"Install ServiceDash on the GARW ({LIBRARY_DIR}/{SERVICE_DASH})? "
                                               "It lists your service items on the unit, most urgent first.",
                                     parent=root):
            return
        svc["dash_offered"] = True                # (no need to offer it again this session)
        svc_install_dash()

    def svc_install_dash() -> None:
        """Install the bundled ServiceDash the same way as a dash zip, then say how to turn it on."""
        src = bundled_dash_dir(SERVICE_DASH)
        if src is None:
            messagebox.showerror(APP_NAME, "ServiceDash isn't included in this copy of GARW Genie.", parent=root)
            return
        tmp = Path(tempfile.mkdtemp(prefix="garw_servicedash_"))
        zpath = tmp / f"{SERVICE_DASH}.zip"
        try:
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                for f in sorted(src.rglob("*")):
                    if f.is_file() and not f.name.startswith("."):
                        z.write(f, f"{SERVICE_DASH}/{f.relative_to(src).as_posix()}")
            pkgs = validate_zip(str(zpath))
        except (OSError, ValidationError) as e:
            shutil.rmtree(tmp, ignore_errors=True)
            messagebox.showerror(APP_NAME, f"ServiceDash couldn't be prepared: {e}", parent=root)
            return
        shutil.rmtree(tmp, ignore_errors=True)
        note = ("To see it on the unit, make it an active screen: Device Dashes tab → Active screens… → choose "
                "ServiceDash for one of the slots → Apply to device. It shows the list you save from the Service "
                "tab (Save to GARW).")
        start(lambda: install_packages(pkgs, "GARW Genie (built in)", note=note))

    def svc_merge_remote_history(raw: Optional[bytes]) -> int:
        """Fold the GARW's history into this one (minus entries removed here). Returns how many were new."""
        if not raw:
            return 0
        u, entries = _svc.parse_history(raw.decode("utf-8", "replace"))
        entries = [e for e in _svc.convert_history(entries, u, svc["units"]) if not hist_removed(e)]
        before = len(svc["history"])
        svc["history"] = _svc.merge_history(svc["history"], entries)
        svc_save_history()
        return len(svc["history"]) - before

    def svc_text() -> str:
        return _svc.format_service(svc["units"], svc["items"])

    def svc_save_local():
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            SVC_LOCAL.write_text(svc_text(), encoding="utf-8")
        except OSError as e:
            log(f"WARNING: couldn't save the service list here: {e}")

    def svc_load_local():
        try:
            svc["units"], svc["items"] = _svc.parse_service(SVC_LOCAL.read_text(encoding="utf-8"))
        except OSError:
            pass

    def svc_text_hash(t: str) -> str:
        import hashlib
        return hashlib.sha1("\n".join(ln for ln in t.replace("\r", "").split("\n")
                                      if ln.strip() and not ln.startswith("#")).encode("utf-8")).hexdigest()

    def svc_hist_hash(entries=None) -> str:
        """Fingerprint of a history (this one by default), written the way it's saved."""
        return svc_text_hash(_svc.format_history(svc["units"], svc["history"] if entries is None else entries))

    def svc_set_hist_synced(raw: Optional[bytes]) -> None:
        """Remember the history as the unit has it (`raw`: its service_history.txt, None = it has none)."""
        entries = []
        if raw:
            u, entries = _svc.parse_history(raw.decode("utf-8", "replace"))
            entries = _svc.convert_history(entries, u, svc["units"])
        svc["hist_synced"] = svc_hist_hash(entries)
        cfg["service_hist_synced"] = svc["hist_synced"]
        try:
            save_config(cfg)
        except OSError:
            pass

    def svc_unsaved() -> tuple:
        """(the list has changes the unit doesn't, the history has) — since the last Save or Read."""
        list_changed = svc_text_hash(svc_text()) != svc["synced"] and bool(svc["items"] or svc["synced"])
        hist_changed = svc_hist_hash() != svc["hist_synced"] and bool(svc["history"] or svc["hist_synced"])
        return list_changed, hist_changed

    if _svc is not None:
        svc_load_local()
        svc_load_history()
        svc_seed_history()
        svc_merge_duplicates()
        # one row: the odometer, today and what's unsaved on the left; Read / Install ServiceDash / Save on the
        # right (packed first, so on a narrow window the text gives way, not the buttons)
        svc_top = ttk.Frame(tab_svc)
        svc_top.pack(fill="x", pady=(0, 6))
        svc_btn_save = ttk.Button(svc_top, text="Save to GARW", style="Accent.TButton")
        svc_btn_save.pack(side="right")
        svc_btn_dash = ttk.Button(svc_top, text="Install ServiceDash", command=lambda: svc_install_dash_manual())
        svc_btn_dash.pack(side="right", padx=(0, 6))
        svc_btn_read = ttk.Button(svc_top, text="Read from GARW")
        svc_btn_read.pack(side="right", padx=(0, 6))
        ttk.Label(svc_top, text="Odometer now:").pack(side="left")
        svc_odo = tk.StringVar(value=str(cfg.get("service_odo", "")))
        svc_odo_entry = ttk.Entry(svc_top, textvariable=svc_odo, width=10)
        svc_odo_entry.pack(side="left", padx=(4, 4))
        svc_units = tk.StringVar(value=svc["units"])
        svc_units_cb = ttk.Combobox(svc_top, textvariable=svc_units, values=("mi", "km"), state="readonly", width=4)
        svc_units_cb.pack(side="left")
        svc_info_btn = ttk.Button(svc_top, text="ⓘ", width=2, style="Icon.TButton", command=lambda: svc_toggle_intro())
        svc_info_btn.pack(side="left", padx=(6, 0))
        svc_today_lbl = ttk.Label(svc_top, style="Muted.TLabel")
        svc_today_lbl.pack(side="left", padx=(8, 0))
        svc_note = ttk.Label(svc_top, style="Muted.TLabel")
        svc_note.pack(side="left")
        svc_track = tk.BooleanVar(value=bool(cfg.get("service_track")))
        # what the tab is for: shown the first time, then folded away behind ⓘ
        svc_intro = ttk.Label(tab_svc, style="Muted.TLabel", wraplength=1100, justify="left",
                              text="When each item was last done and when it's next due. Save to GARW puts the list "
                                   "on the unit, where the IC7 warns by odometer; date rules are checked here, since "
                                   "the IC7 has no clock. The ready-made items follow the Lotus schedule — adjust any "
                                   "to suit your car.")
        # wrap to the window's width, so none of it is cut off on a narrow screen
        svc_intro.bind("<Configure>", lambda e: svc_intro.configure(wraplength=max(300, e.width - 8)))

        def svc_toggle_intro(show: Optional[bool] = None):
            show = (not svc_intro.winfo_ismapped()) if show is None else show
            if show:
                svc_intro.pack(anchor="w", fill="x", pady=(0, 8), after=svc_top)
            else:
                svc_intro.pack_forget()
        if not cfg.get("service_intro_seen"):
            svc_toggle_intro(True)
            cfg["service_intro_seen"] = True
            try:
                save_config(cfg)
            except OSError:
                pass

        svc_box = ttk.Frame(tab_svc)            # the list with its scroll bars (rows down, columns across)
        svc_box.columnconfigure(0, weight=1)
        svc_box.rowconfigure(0, weight=1)
        svc_tv = ttk.Treeview(svc_box, columns=SVC_COLS, show="headings",
                              height=5, selectmode="browse", style="State.Treeview")
        for c, w, an in (("item", 170, "w"), ("details", 170, "w"), ("last_odo", 105, "e"), ("last_date", 110, "w"),
                         ("every", 150, "w"), ("next", 180, "w"), ("status", 220, "w")):
            svc_tv.heading(c, text=SVC_HEAD[c], command=lambda c=c: svc_sort_by(c))
            svc_tv.column(c, width=w, anchor=an, stretch=(c == "status"))
        svc_ys = ttk.Scrollbar(svc_box, orient="vertical", command=svc_tv.yview)
        svc_xs = ttk.Scrollbar(svc_box, orient="horizontal", command=svc_tv.xview)
        svc_tv.configure(yscrollcommand=svc_ys.set, xscrollcommand=svc_xs.set)
        svc_tv.grid(row=0, column=0, sticky="nsew")
        svc_ys.grid(row=0, column=1, sticky="ns")
        svc_xs.grid(row=1, column=0, sticky="ew")
        svc_box.pack(fill="both", expand=True)
        svc_tv.tag_configure("overdue", foreground=P["err"])
        svc_tv.tag_configure("soon", foreground=P["warn"])
        svc_tv.tag_configure("ok", foreground=P["ok"])
        svc_tv.tag_configure("unknown", foreground=P["muted"])
        svc_bar = ttk.Frame(tab_svc)
        # packed at the bottom ahead of the list, so on a short or scaled screen the list shrinks, not the buttons
        svc_bar.pack(side="bottom", fill="x", pady=(8, 0), before=svc_box)
        svc_btn_add = ttk.Menubutton(svc_bar, text="Add item")
        svc_btn_add.pack(side="left")
        svc_btn_done = ttk.Button(svc_bar, text="Done today", style="Accent.TButton")
        svc_btn_done.pack(side="left", padx=(12, 0))
        svc_btn_edit = ttk.Button(svc_bar, text="Edit…")
        svc_btn_edit.pack(side="left", padx=(6, 0))
        svc_btn_del = ttk.Button(svc_bar, text="Remove")
        svc_btn_del.pack(side="left", padx=(6, 0))
        svc_btn_hist = ttk.Button(svc_bar, text="History…")
        svc_btn_hist.pack(side="left", padx=(18, 0))
        svc_track_cb = ttk.Checkbutton(svc_bar, variable=svc_track, command=lambda: svc_track_changed())
        svc_track_cb.pack(side="right")

        def svc_apply_track(it):
            """A new item, with its track interval when track-use mode is on."""
            tv_ = _svc.track_values(it.name, svc["units"]) if svc_track.get() else None
            if tv_ is None:
                return it
            import dataclasses as _dc
            return _dc.replace(it, every_odo=tv_[0], every_months=tv_[1])

        def svc_track_changed():
            """Track use on: oil and brake checks move to the Lotus special-conditions intervals (what each had is
            kept to go back to); off: back to what they had."""
            import dataclasses as _dc
            on = svc_track.get()
            u = svc["units"]
            prev = dict(cfg.get("service_track_prev") or {})
            changed = []
            for k, it in enumerate(svc["items"]):
                tv_ = _svc.track_values(it.name, u)
                if tv_ is None:
                    continue
                if on:
                    prev[it.name] = [it.every_odo, it.every_months, u]
                    svc["items"][k] = _dc.replace(it, every_odo=tv_[0], every_months=tv_[1])
                else:
                    p_ = prev.pop(it.name, None)
                    if p_:
                        o_, m_, pu = (list(p_) + [u])[:3]
                        if o_ is not None and pu != u:
                            o_ = int(round(o_ * (_svc.KM_PER_MI if u == "km" else 1 / _svc.KM_PER_MI)))
                    else:
                        base = _svc.preset_item(it.name, u)
                        o_, m_ = base.every_odo, base.every_months
                    svc["items"][k] = _dc.replace(it, every_odo=o_, every_months=m_)
                changed.append(it.name)
            cfg["service_track"] = on
            cfg["service_track_prev"] = prev
            save_config(cfg)
            log("Service: track use " + ("on" if on else "off") + (" — " + ", ".join(changed) + " now every "
                + ("4,000 mi (Lotus special conditions)" if on else "their usual interval") if changed else
                " (no oil or brake-check item in the list yet)") + ". Save to GARW so the IC7 warns to match.")
            svc_changed(svc_selected())

        def svc_odo_value():
            v = svc_odo.get().strip().replace(",", "")
            try:
                return float(v) if v else None
            except ValueError:
                return None

        svc_sort = {"col": (cfg.get("service_sort") or ["status", False])[0],
                    "desc": bool((cfg.get("service_sort") or ["status", False])[1])}
        if svc_sort["col"] not in SVC_COLS:
            svc_sort.update(col="status", desc=False)

        def svc_sort_by(col: str):
            """Click a heading: sort by it; again: the other way round. Status = most urgent first."""
            if svc_sort["col"] == col:
                svc_sort["desc"] = not svc_sort["desc"]
            else:
                svc_sort.update(col=col, desc=False)
            cfg["service_sort"] = [svc_sort["col"], svc_sort["desc"]]
            try:
                save_config(cfg)
            except OSError:
                pass
            svc_fill(svc_selected())

        def svc_fill(select: Optional[int] = None):
            today = datetime.now().date()
            odo = svc_odo_value()
            u = svc["units"]
            last_odo = svc_last_odo()
            odd = ""
            if odo is not None and last_odo is not None:
                if odo < last_odo:
                    odd = f"⚠ lower than the last on record ({last_odo:,} {u})"
                elif odo > last_odo + (20000 if u == "mi" else 32000):
                    odd = f"⚠ {int(round(odo - last_odo)):,} {u} above the last on record — a typo?"
            # (no date here: the computer's clock is on screen anyway — only what needs the user's eye)
            svc_today_lbl.configure(text=odd if odo is not None else "enter the odometer")
            svc_track_cb.configure(text="Track use (oil & brakes every " + ("4,000 mi" if u == "mi" else "6,400 km")
                                        + ")")
            svc_tv.delete(*svc_tv.get_children())
            rank = {"overdue": 0, "soon": 1, "ok": 2, "unknown": 3}
            counts = {"overdue": 0, "soon": 0}
            dues = [(i, it, _svc.due(it, odo, today, u)) for i, it in enumerate(svc["items"])]

            def urgency(t):
                # most urgent first: overdue, due soon, OK, then items without a rule; within each, the soonest first
                return (rank[t[2].state], t[2].left_days if t[2].left_days is not None else 10 ** 6,
                        t[2].left_odo if t[2].left_odo is not None else 10 ** 9, t[1].name.lower())
            col, desc = svc_sort["col"], svc_sort["desc"]
            if col == "status":
                dues.sort(key=urgency, reverse=desc)
            else:
                def key_of(t):
                    i_, it_, d_ = t
                    return {"item": it_.name.lower(),
                            "details": it_.details.lower() or None,
                            "last_odo": it_.done_odo,
                            "last_date": it_.done_date,
                            "every": (it_.every_odo or 10 ** 9, it_.every_months or 10 ** 6)
                            if (it_.every_odo or it_.every_months) else None,
                            "next": (d_.due_odo if d_.due_odo is not None else 10 ** 9,
                                     d_.due_date or date_cls.max) if (d_.due_odo is not None or d_.due_date) else None,
                            }[col]
                have = [t for t in dues if key_of(t) is not None]
                blank = [t for t in dues if key_of(t) is None]           # empty cells last, either way
                have.sort(key=lambda t: (key_of(t), urgency(t)), reverse=desc)
                dues = have + sorted(blank, key=urgency)
            for c in SVC_COLS:
                svc_tv.heading(c, text=SVC_HEAD[c] + ((" ▼" if desc else " ▲") if c == col else ""))
            for i, it, d in dues:
                last_odo = f"{it.done_odo:,} {u}" if it.done_odo is not None else "—"
                last_date = f"{it.done_date:%d %b %Y}" if it.done_date else "—"
                every = " or ".join(x for x in ((f"{it.every_odo:,} {u}" if it.every_odo else ""),
                                                (f"{it.every_months} months" if it.every_months else "")) if x) or "—"
                if svc_track.get() and _svc.track_values(it.name, u) is not None:
                    every += "  (track)"
                nxt = " or ".join(x for x in ((f"{d.due_odo:,} {u}" if d.due_odo is not None else ""),
                                              (f"{d.due_date:%d %b %Y}" if d.due_date else "")) if x) or "—"
                label = ("OK" if d.state == "ok" else d.text[:1].upper() + d.text[1:])
                by_odo = d.left_odo is not None and d.left_odo <= (it.warn_odo or 0)
                if d.state in ("overdue", "soon") and not by_odo:
                    label += "  (by date — Genie only)"
                gap = _svc.missing(it, u)
                if d.state != "unknown" and gap:
                    label += f"  · {gap} to check that too"      # one rule works, the other is missing its start
                if d.state in counts:
                    counts[d.state] += 1
                made = _svc.dot_date(it.dot)
                details = " · ".join(x for x in (_svc.note_first_line(it.details),
                                                 (f"made {made:%b %Y} (DOT {it.dot})" if made else "")) if x) or ""
                svc_tv.insert("", "end", iid=str(i), values=(it.name, details, last_odo, last_date, every, nxt, label),
                              tags=(d.state,))
            if select is not None and str(select) in svc_tv.get_children():
                svc_tv.selection_set(str(select))
                svc_tv.see(str(select))
            bits = []
            if counts["overdue"]:
                bits.append(f"{counts['overdue']} overdue")
            if counts["soon"]:
                bits.append(f"{counts['soon']} due soon")
            due_n = counts["overdue"] + counts["soon"]
            try:
                nb.tab(tab_svc, text=f"Service ({due_n} due)" if due_n else "Service")
            except tk.TclError:
                pass
            if bits and not svc.get("nudged"):
                svc["nudged"] = True               # once, at start-up: the overdue items without opening the tab
                log(f"Service: {', '.join(bits)} — see the Service tab.")
            list_changed, hist_changed = svc_unsaved()
            # whether it's saved first: on a narrow window the end of this line is what gets cut
            svc_note.configure(text=("  ·  " if svc_today_lbl.cget("text") else "") + "  ·  ".join(x for x in ((
                "not saved" if list_changed else "history not saved" if hist_changed
                else "saved" if svc["items"] else "add the items you look after"), ", ".join(bits)) if x))

        def svc_changed(select: Optional[int] = None):
            svc_save_local()
            svc_fill(select)

        def svc_selected() -> Optional[int]:
            sel = svc_tv.selection()
            return int(sel[0]) if sel else None

        def svc_edit_dialog(it, title: str, index: Optional[int] = None):
            """Edit one item (svc["items"][index], or a new one when None); returns the edited copy, or None."""
            dlg = tk.Toplevel(root)
            dlg.title(title)
            dlg.configure(bg=P["bg"])
            dlg.transient(root)
            frm = ttk.Frame(dlg, padding=14)
            frm.pack(fill="both", expand=True)
            u = svc["units"]
            fields = [("name", f"Item (up to {_svc.MAX_NAME} characters)", it.name),
                      ("done_odo", f"Last done at (odometer, {u})", "" if it.done_odo is None else str(it.done_odo)),
                      ("done_date", "Last done on (YYYY-MM-DD)", it.done_date.isoformat() if it.done_date else ""),
                      ("every_odo", f"Every ({u})", "" if it.every_odo is None else str(it.every_odo)),
                      ("every_months", "Every (months)", "" if it.every_months is None else str(it.every_months)),
                      ("warn_odo", f"Warn this far ahead ({u})", "" if it.warn_odo is None else str(it.warn_odo)),
                      ("warn_days", "Warn this many days ahead", "" if it.warn_days is None else str(it.warn_days)),
                      ("details", "Details (optional)", it.details),
                      ("dot", "Tire DOT date code (WWYY)", it.dot)]
            vars_ = {}
            dot_widgets = []
            for r, (k, lab, val) in enumerate(fields):
                lw = ttk.Label(frm, text=lab)
                lw.grid(row=r, column=0, sticky="w", pady=3)
                v = tk.StringVar(value=val)
                cell = ttk.Frame(frm)
                cell.grid(row=r, column=1, sticky="w", padx=(10, 0), pady=3)
                if k == "details":           # free text, any length, several lines
                    details_box = note_box(cell, height=5, width=44)
                    details_box.insert("1.0", val)
                    details_box.pack(side="left")
                    lw.grid_configure(sticky="nw", pady=(6, 3))
                    continue
                # the name is as wide as it may be long, so the whole of it always shows
                ew = ttk.Entry(cell, textvariable=v, width=_svc.MAX_NAME + 6 if k == "name" else 14)
                ew.pack(side="left")
                vars_[k] = v
                if k == "name":              # typed or pasted: never past the limit (the rest is cut, with a beep)
                    def cap_name(*_a, v=v):
                        t_ = v.get()
                        if len(t_) > _svc.MAX_NAME:
                            v.set(t_[:_svc.MAX_NAME])
                            dlg.bell()
                    v.trace_add("write", cap_name)
                if k == "done_date":         # one click for "done today"; left empty, it's unknown (not assumed)
                    ttk.Button(cell, text="Today", width=7,
                               command=lambda v=v: v.set(datetime.now().date().isoformat())).pack(side="left",
                                                                                                  padx=(6, 0))
                elif k == "done_odo":        # the GARW's odometer when connected, else 'Odometer now'
                    def now_odo(v=v):
                        def fallback(reading=None):
                            if reading is not None:
                                v.set(str(reading))
                                return
                            o_ = svc_odo_value()
                            if o_ is None:
                                messagebox.showinfo(APP_NAME, "Enter the odometer reading next to 'Odometer now' "
                                                              "first (or connect to the GARW).", parent=dlg)
                            else:
                                v.set(str(int(round(o_))))
                        if mon.get("unit"):
                            svc_fetch_unit_odo(lambda r: dlg.winfo_exists() and fallback(r))
                        else:
                            fallback()
                    ttk.Button(cell, text="Now", width=7, command=now_odo).pack(side="left", padx=(6, 0))
                if k == "dot":
                    dot_widgets = [lw, cell]
            hint = ttk.Label(frm, style="Muted.TLabel", wraplength=560, justify="left")
            hint.grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(8, 0))

            def tire_fields(*_a):
                """The DOT date code only for tire items (follows the name as it's typed)."""
                tire = _svc.is_tire(vars_["name"].get())
                for w in dot_widgets:
                    if tire:
                        w.grid()
                    else:
                        w.grid_remove()
                hint.configure(text="Leave a box empty when it doesn't apply — e.g. brake fluid goes by months only, "
                                    "brake pads by distance only. Details: oil grade, filter, tire brand / size…"
                               + (" The DOT date code is the last 4 digits on the tire's sidewall (1422 = week 14 of "
                                  "2022): the 'every N months' age then counts from when the tires were made, not "
                                  "fitted." if tire else ""))
            vars_["name"].trace_add("write", tire_fields)
            tire_fields()
            out = {}

            def ok():
                name = _svc.clean_name(vars_["name"].get())
                if not name:
                    messagebox.showerror(APP_NAME, "Give the item a name.", parent=dlg)
                    return
                if any(k != index and o.name.casefold() == name.casefold() for k, o in enumerate(svc["items"])):
                    messagebox.showerror(APP_NAME, f"'{name}' is already in the list. To record a new service of "
                                                   "it, pick it and use Done today: one item per service, with "
                                                   "every one kept in its history.", parent=dlg)
                    return
                vals = {}
                for k in ("done_odo", "every_odo", "every_months", "warn_odo", "warn_days"):
                    t = vars_[k].get().strip().replace(",", "")
                    if t and not re.fullmatch(r"\d+(\.\d+)?", t):
                        messagebox.showerror(APP_NAME, f"'{t}' isn't a number.", parent=dlg)
                        return
                    vals[k] = int(round(float(t))) if t else None
                t = vars_["done_date"].get().strip()
                try:
                    vals["done_date"] = date_cls.fromisoformat(t) if t else None
                except ValueError:
                    messagebox.showerror(APP_NAME, f"'{t}' isn't a date — use YYYY-MM-DD, e.g. 2026-11-01.", parent=dlg)
                    return
                if vals["done_date"] and vals["done_date"] > datetime.now().date():
                    messagebox.showerror(APP_NAME, "The last-done date is in the future.", parent=dlg)
                    return
                dot = _svc.clean_dot(vars_["dot"].get()) if _svc.is_tire(name) else ""
                if dot and _svc.dot_date(dot) is None:
                    messagebox.showerror(APP_NAME, f"'{vars_['dot'].get().strip()}' isn't a DOT date code — it's 4 "
                                                   "digits, week then year: 1422 = week 14 of 2022.", parent=dlg)
                    return
                cand = _svc.ServiceItem(name=name, dot=dot, details=_svc.clean_details(details_box.get("1.0", "end")),
                                        **vals)
                gap = _svc.missing(cand, svc["units"])
                if gap and (cand.done_odo is not None or cand.done_date is not None) and not messagebox.askyesno(
                        APP_NAME, f"To check every rule of '{name}', {gap}. Without it, that rule isn't checked. "
                                  "Save anyway?", parent=dlg):
                    return
                out["item"] = cand
                dlg.destroy()
            btns = ttk.Frame(frm)
            btns.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(12, 0))
            ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
            ttk.Button(btns, text="OK", style="Accent.TButton", command=ok).pack(side="right", padx=(0, 6))
            dlg.bind("<Return>", lambda _e: None if isinstance(dlg.focus_get(), tk.Text) else ok())
            dlg.bind("<Escape>", lambda _e: dlg.destroy())
            dlg.grab_set()
            dlg.wait_window()
            return out.get("item")

        from datetime import date as date_cls

        def svc_add(name: Optional[str]):
            have = [k for k, o in enumerate(svc["items"]) if name and o.name.casefold() == name.casefold()]
            if have:
                if messagebox.askyesno(APP_NAME, f"'{name}' is already in the list. Record a new service of it "
                                                 "(Done today) instead? Its earlier services stay in its history.",
                                       parent=root):
                    svc_tv.selection_set(str(have[0]))
                    svc_tv.see(str(have[0]))
                    svc_done()
                return
            it = svc_apply_track(_svc.preset_item(name, svc["units"])) if name else _svc.ServiceItem(name="")
            new = svc_edit_dialog(it, "Add service item")
            if new:
                svc["items"].append(new)
                if new.done_date is not None:
                    svc_record(_svc.HistoryEntry(when=new.done_date, odo=new.done_odo, item=new.name))
                svc_changed(len(svc["items"]) - 1)

        def svc_add_schedule():
            have = {o.name.casefold() for o in svc["items"]}
            new = [n for n in _svc.LOTUS_SCHEDULE if n.casefold() not in have]
            if not new:
                messagebox.showinfo(APP_NAME, "Every item of the Lotus schedule is already in the list.", parent=root)
                return
            if not messagebox.askyesno(
                    APP_NAME, "Add the Lotus Elise service schedule (Service Notes, section OI)?\n\n"
                              + "\n".join(f"•  {n}" for n in new)
                              + ("\n\nAlready in the list, so left as they are: "
                                 + ", ".join(n for n in _svc.LOTUS_SCHEDULE if n not in new) if len(new) <
                                 len(_svc.LOTUS_SCHEDULE) else "")
                              + "\n\nThen set when each was last done (Edit…, or Done today if it's just been done).",
                    parent=root):
                return
            for n in new:
                svc["items"].append(svc_apply_track(_svc.preset_item(n, svc["units"])))
            svc_changed()
            log(f"Service: added the Lotus schedule — {len(new)} item(s).")

        add_menu = tk.Menu(svc_btn_add, tearoff=0)
        add_menu.add_command(label="The whole Lotus schedule…", command=svc_add_schedule)
        add_menu.add_separator()
        for n, *_rest in _svc.PRESETS:
            add_menu.add_command(label=n, command=lambda n=n: svc_add(n))
        add_menu.add_separator()
        add_menu.add_command(label="Other…", command=lambda: svc_add(None))
        svc_btn_add["menu"] = add_menu

        def svc_edit():
            i = svc_selected()
            if i is None:
                messagebox.showinfo(APP_NAME, "Pick an item in the list first.", parent=root)
                return
            old = svc["items"][i]
            new = svc_edit_dialog(old, "Edit service item", i)
            if new:
                svc["items"][i] = new
                past = [e for e in svc["history"] if e.item == old.name]
                moved = False
                if new.name != old.name and past and messagebox.askyesno(
                        APP_NAME, f"Move its {len(past)} history entr{'y' if len(past) == 1 else 'ies'} from "
                                  f"'{old.name}' to '{new.name}' too?", parent=root):
                    import dataclasses as _dc
                    svc["history"] = _svc.sort_history([_dc.replace(e, item=new.name) if e.item == old.name else e
                                                        for e in svc["history"]])
                    svc["removed"].update(hist_key(e) for e in past)   # (so the GARW's copy doesn't bring them back)
                    svc_save_removed()
                    svc_save_history()
                    moved = True
                if (new.done_date, new.done_odo) != (old.done_date, old.done_odo) and new.done_date is not None:
                    svc_edit_history(old, new, moved or new.name == old.name)
                svc_changed(i)

        def svc_edit_history(old, new, same_history: bool):
            """The last done changed in Edit: a fix to the old entry (that entry is corrected, keeping its note), or a
            newer service (added, the old one kept)."""
            import dataclasses as _dc
            u = svc["units"]

            def fmt(d_, o_):
                return " · ".join(x for x in ((f"{o_:,} {u}" if o_ is not None else ""),
                                              (f"{d_:%d %b %Y}" if d_ else "")) if x)
            hit = [e for e in svc["history"] if same_history and e.item == new.name and e.when == old.done_date
                   and e.odo == old.done_odo]
            entry = _svc.HistoryEntry(when=new.done_date, odo=new.done_odo, item=new.name)
            if hit and messagebox.askyesno(
                    APP_NAME, f"Was the last done of '{new.name}' wrong ({fmt(old.done_date, old.done_odo)})?\n\n"
                              f"Yes: correct that history entry to {fmt(new.done_date, new.done_odo)}.\n"
                              "No: keep it, and add this as a newer service.", parent=root):
                e = hit[-1]
                svc["history"] = [x for x in svc["history"] if x != e]
                svc["removed"].add(hist_key(e))
                svc_save_removed()
                svc_record(_dc.replace(entry, note=e.note))
            else:
                svc_record(entry)

        def svc_last_odo() -> Optional[int]:
            """The highest odometer reading Genie has on record (items' last done and the history)."""
            vals = [it.done_odo for it in svc["items"] if it.done_odo is not None] + \
                   [e.odo for e in svc["history"] if e.odo is not None]
            return max(vals) if vals else None

        def svc_odo_suspect(odo: float, parent, when=None) -> bool:
            """Ask about an odometer reading that looks like a typo, for a service on `when` (default today): lower
            than a reading recorded on or before that date, higher than one recorded after it, or a big jump above
            the last one. True = go ahead."""
            when = when or datetime.now().date()
            u = svc["units"]
            jump = 20000 if u == "mi" else 32000
            recs = [(it.done_date, it.done_odo) for it in svc["items"] if it.done_date and it.done_odo is not None]
            recs += [(e.when, e.odo) for e in svc["history"] if e.odo is not None]
            before = [o for d_, o in recs if d_ <= when]
            after = [o for d_, o in recs if d_ > when]
            lo = max(before) if before else None
            hi = min(after) if after else None
            n = f"{int(round(odo)):,} {u}"
            msg = None
            if lo is not None and odo < lo:
                msg = f"{n} is lower than a reading recorded on or before that date ({lo:,} {u})."
            elif hi is not None and odo > hi:
                msg = f"{n} is higher than a reading recorded after that date ({hi:,} {u})."
            elif lo is not None and hi is None and odo > lo + jump:
                msg = f"{n} is {int(round(odo - lo)):,} {u} more than the last reading on record ({lo:,} {u})."
            if msg is None:
                return True
            return messagebox.askyesno(APP_NAME, msg + " Use it anyway?", icon="warning", parent=parent)

        def svc_done():
            i = svc_selected()
            if i is None:
                messagebox.showinfo(APP_NAME, "Pick the item you've just done in the list first.", parent=root)
                return
            it = svc["items"][i]
            odo = svc_odo_value()
            if odo is None:
                odo = svc_last_odo()
            # new tires: ask for their DOT code (a tire item that has one, or the tires-fitted kind)
            ask_dot = bool(it.dot) or (_svc.is_tire(it.name) and bool(it.every_months))
            got = svc_done_dialog(it, i, None if odo is None else int(round(odo)), dot=it.dot if ask_dot else None,
                                  checklist=_svc.is_scheduled_service(it.name))
            if got is None:
                return
            when, done_odo, note, dot, checks, also = got
            if ask_dot and dot and dot != it.dot:
                note = (note + "\n" if note else "") + f"DOT {dot}"
            svc_mark_done(i, when, done_odo, note, checks=checks, dot=dot if ask_dot else None)
            for k in also:                       # the other items done at the same service
                svc_mark_done(k, when, done_odo, f"with the {it.name.lower()}", quiet=True)
            if done_odo is not None and when == datetime.now().date() and svc_odo_value() is None:
                svc_odo.set(str(done_odo))
            svc_changed(i)

        def svc_mark_done(i: int, when, done_odo, note: str, checks: str = "", dot: Optional[str] = None,
                          quiet: bool = False):
            """Item i done on `when` at `done_odo`: into its history and, unless it was last done more recently, its
            last done."""
            import dataclasses as _dc
            it = svc["items"][i]
            if it.done_date is not None and when < it.done_date:
                # an older service being filled in: into the history, but the item keeps its newer last-done
                if not quiet:
                    messagebox.showinfo(APP_NAME, f"Added to the history. '{it.name}' was last done more recently "
                                                  f"({it.done_date:%d %b %Y}), so its next due date stays as it is.",
                                        parent=root)
            else:
                svc["items"][i] = _dc.replace(it, done_odo=done_odo, done_date=when,
                                              dot=dot if dot is not None else it.dot)
            svc_record(_svc.HistoryEntry(when=when, odo=done_odo, item=it.name, note=_svc.clean_note(note),
                                         checks=checks))

        def note_box(parent, height=3, width=60):
            """A multi-line note (Return adds a line; the dialog's OK is the button)."""
            t = tk.Text(parent, height=height, width=width, wrap="word", bg=P["field"], fg=P["text"],
                        insertbackground=P["text"], relief="flat", highlightthickness=1,
                        highlightbackground=P["panel"], highlightcolor=P["accent"],
                        font="TkDefaultFont", padx=6, pady=4, undo=True)
            return t

        def svc_last_checked(name: str, before=None):
            """The item's latest service with a checklist (before `before`, if given), or None."""
            got = [e for e in svc["history"] if e.item == name and e.checks and (before is None or e.when < before)]
            return got[-1] if got else None

        def checklist_panel(parent, initial: str = "", prev: Optional[dict] = None):
            """The Lotus checklist (Service Notes section OI): a tick and a remark per operation, the last service's
            remark beside it. (frame, get) — get() gives the encoded checks of the ticked lines."""
            frame = ttk.Frame(parent)
            hdr = ttk.Frame(frame)
            hdr.pack(fill="x", pady=(0, 2))
            ttk.Label(hdr, text="Lotus checklist — tick what was done, add a remark where useful:").pack(side="left")
            box = ttk.Frame(frame)
            box.pack(fill="both", expand=True)
            cv = tk.Canvas(box, bg=P["bg"], highlightthickness=0, height=330, width=640)
            sb = ttk.Scrollbar(box, orient="vertical", command=cv.yview)
            inner = ttk.Frame(cv)
            inner.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all")))
            cv.create_window((0, 0), window=inner, anchor="nw")
            cv.configure(yscrollcommand=sb.set)
            cv.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")

            def wheel(e):
                d_ = e.delta if abs(e.delta) < 20 else e.delta // 120
                cv.yview_scroll(-d_ if d_ else (1 if getattr(e, "num", 0) == 5 else -1), "units")
            init = _svc.decode_checks(initial)
            prev = prev or {}
            check_vars, remark_vars = {}, {}
            widgets = [cv, inner]
            r, section = 0, None
            for op, sec, what in _svc.LOTUS_CHECKS:
                if sec != section:
                    section = sec
                    ttk.Label(inner, text=sec, style="Muted.TLabel").grid(row=r, column=0, columnspan=3, sticky="w",
                                                                         pady=(6 if r else 0, 1))
                    r += 1
                check_vars[op] = tk.BooleanVar(value=op in init)
                remark_vars[op] = tk.StringVar(value=init.get(op, ""))
                cb_ = ttk.Checkbutton(inner, text=what, variable=check_vars[op])
                cb_.grid(row=r, column=0, sticky="w", padx=(8, 0))
                re_ = ttk.Entry(inner, textvariable=remark_vars[op], width=18)
                re_.grid(row=r, column=1, sticky="w", padx=(8, 4), pady=1)
                widgets += [cb_, re_]
                if prev.get(op):                   # what was noted last time, e.g. the pad thickness then
                    lb = ttk.Label(inner, text=f"last: {prev[op]}", style="Muted.TLabel")
                    lb.grid(row=r, column=2, sticky="w", padx=(2, 6))
                    widgets.append(lb)
                # typing a remark ticks the line
                remark_vars[op].trace_add("write", lambda *_a, op=op: remark_vars[op].get().strip()
                                          and check_vars[op].set(True))
                r += 1
            for w_ in widgets:
                w_.bind("<MouseWheel>", wheel)

            def tick_all():
                on = not all(v_.get() for v_ in check_vars.values())
                for v_ in check_vars.values():
                    v_.set(on)
            ttk.Button(hdr, text="Tick all", command=tick_all).pack(side="right")
            inner.update_idletasks()
            cv.configure(width=inner.winfo_reqwidth() + 4)       # the whole row shows, remark box included

            def get() -> str:
                return _svc.encode_checks({op: remark_vars[op].get() for op in check_vars if check_vars[op].get()})
            return frame, get

        def svc_done_dialog(it, index: int, odo: Optional[int], dot: Optional[str] = None, checklist: bool = False):
            """Record a service done: the date (today unless changed), the odometer, a note for the history, for new
            tires their DOT code (when `dot` isn't None), and for a scheduled service the Lotus checklist plus the other
            items done at the same time. (date, odo or None, note, dot, checks, [item indexes]) or None."""
            dlg = tk.Toplevel(root)
            dlg.title("Scheduled service done" if checklist else "Service done")
            dlg.configure(bg=P["bg"])
            dlg.transient(root)
            frm = ttk.Frame(dlg, padding=14)
            frm.pack(fill="both", expand=True)
            u = svc["units"]
            ttk.Label(frm, text=f"Mark '{it.name}' as done:", wraplength=560, justify="left").grid(
                row=0, column=0, columnspan=2, sticky="w")
            dv_date = tk.StringVar(value=datetime.now().date().isoformat())
            dv_odo = tk.StringVar(value="" if odo is None else str(odo))
            ttk.Label(frm, text="Done on (YYYY-MM-DD)").grid(row=1, column=0, sticky="w", pady=(10, 3))
            ttk.Entry(frm, textvariable=dv_date, width=14).grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(10, 3))
            ttk.Label(frm, text=f"At (odometer, {u})").grid(row=2, column=0, sticky="w", pady=3)
            odo_cell = ttk.Frame(frm)
            odo_cell.grid(row=2, column=1, sticky="w", padx=(10, 0), pady=3)
            ttk.Entry(odo_cell, textvariable=dv_odo, width=14).pack(side="left")
            odo_src = ttk.Label(odo_cell, style="Muted.TLabel")
            odo_src.pack(side="left", padx=(8, 0))
            if mon.get("unit"):                  # the live reading, unless it's been typed over meanwhile
                odo_src.configure(text="reading the GARW…")
                shown = dv_odo.get()

                def got(reading):
                    try:
                        if reading is not None and dv_odo.get() == shown:
                            dv_odo.set(str(reading))
                        odo_src.configure(text="from the GARW" if reading is not None and dv_odo.get() == str(reading)
                                          else "")
                    except tk.TclError:          # the dialog was closed first
                        pass
                svc_fetch_unit_odo(got)
            row = 3
            also_vars = {}
            if checklist:
                prev_e = svc_last_checked(it.name)
                if prev_e is not None and prev_e.note:
                    ttk.Label(frm, text=f"Last scheduled service ({prev_e.when:%d %b %Y}): "
                                        + prev_e.note.replace("\n", " · "), style="Muted.TLabel", wraplength=640,
                              justify="left").grid(row=row, column=0, columnspan=2, sticky="w", pady=(12, 0))
                    row += 1
                panel, get_checks = checklist_panel(frm, prev=_svc.decode_checks(prev_e.checks) if prev_e else None)
                panel.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=(12, 0))
                row += 1
                # the other items with the same service: their own last done moves too
                others = [(k, o) for k, o in enumerate(svc["items"]) if k != index]
                if others:
                    ttk.Label(frm, text="Also done at this service (each gets its own history entry):",
                              wraplength=560, justify="left").grid(row=row, column=0, columnspan=2, sticky="w",
                                                                   pady=(12, 2))
                    af = ttk.Frame(frm)
                    af.grid(row=row + 1, column=0, columnspan=2, sticky="w")
                    o_now = svc_odo_value()
                    for n_, (k, o) in enumerate(others):
                        st = _svc.due(o, o_now, datetime.now().date(), u).state
                        also_vars[k] = tk.BooleanVar(value=False)
                        ttk.Checkbutton(af, text=o.name + ("  (overdue)" if st == "overdue" else
                                                           "  (due soon)" if st == "soon" else ""),
                                        variable=also_vars[k]).grid(row=n_ // 2, column=n_ % 2, sticky="w",
                                                                    padx=(8, 16), pady=1)
                    row += 2
            ttk.Label(frm, text=("Notes (optional) — findings, parts used, shop, cost:" if checklist else
                                 "Note for the history (optional) — e.g. oil and filter used, shop, cost:"),
                      style="Muted.TLabel", wraplength=560, justify="left").grid(row=row, column=0, columnspan=2,
                                                                                 sticky="w", pady=(10, 2))
            ent = note_box(frm, height=4 if checklist else 3)
            ent.grid(row=row + 1, column=0, columnspan=2, sticky="we")
            row += 2
            dv = tk.StringVar(value=dot or "")
            if dot is not None:
                ttk.Label(frm, text="The tires' DOT date code (last 4 digits on the sidewall, e.g. 1422 = week 14 of "
                                    "2022) — their age counts from it:", style="Muted.TLabel", wraplength=560,
                          justify="left").grid(row=row, column=0, columnspan=2, sticky="w", pady=(10, 2))
                ttk.Entry(frm, textvariable=dv, width=8).grid(row=row + 1, column=0, sticky="w")
                row += 2
            out = {}

            def ok():
                try:
                    when = date_cls.fromisoformat(dv_date.get().strip())
                except ValueError:
                    messagebox.showerror(APP_NAME, "Give the date as YYYY-MM-DD, e.g. 2026-12-20.", parent=dlg)
                    return
                if when > datetime.now().date():
                    messagebox.showerror(APP_NAME, "That date is in the future.", parent=dlg)
                    return
                t = dv_odo.get().strip().replace(",", "")
                if t and not re.fullmatch(r"\d+(\.\d+)?", t):
                    messagebox.showerror(APP_NAME, f"'{t}' isn't a number.", parent=dlg)
                    return
                odo_v = int(round(float(t))) if t else None
                need_odo = [it] + [svc["items"][k] for k, v_ in also_vars.items() if v_.get()]
                needs = [x.name for x in need_odo if x.every_odo]
                if odo_v is None and needs:
                    messagebox.showerror(APP_NAME, f"'{needs[0]}' goes by distance: give the odometer reading, so "
                                                   "the next service can be counted from it.", parent=dlg)
                    return
                if odo_v is not None and not svc_odo_suspect(odo_v, dlg, when):
                    return
                d_ = _svc.clean_dot(dv.get())
                if dot is not None and d_ and _svc.dot_date(d_) is None:
                    messagebox.showerror(APP_NAME, "A DOT date code is 4 digits, week then year: 1422 = week 14 of "
                                                   "2022.", parent=dlg)
                    return
                checks = get_checks() if checklist else ""
                if checklist and not checks and not messagebox.askyesno(
                        APP_NAME, "Nothing on the checklist is ticked. Record the service anyway?", parent=dlg):
                    return
                out["v"] = (when, odo_v, ent.get("1.0", "end"), d_, checks,
                            [k for k, v_ in also_vars.items() if v_.get()])
                dlg.destroy()
            btns = ttk.Frame(frm)
            btns.grid(row=row, column=0, columnspan=2, sticky="e", pady=(12, 0))
            ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
            ttk.Button(btns, text="Mark done", style="Accent.TButton", command=ok).pack(side="right", padx=(0, 6))
            dlg.bind("<Return>", lambda _e: None if isinstance(dlg.focus_get(), tk.Text) else ok())
            dlg.bind("<Escape>", lambda _e: dlg.destroy())
            ent.focus_set()
            dlg.grab_set()
            dlg.wait_window()
            return out.get("v")

        def svc_export(parent, to_print: bool = False):
            """The service record — current status and the full history — as a printable page (HTML: open it and
            print, or print to PDF) or a CSV of the history. to_print: straight to the browser's print dialog."""
            today = datetime.now().date()
            if to_print:
                CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                path = str(CONFIG_DIR / "Service record (print).html")
            else:
                path = filedialog.asksaveasfilename(
                    parent=parent, title="Export the service record", defaultextension=".html",
                    initialfile=f"Service record {today:%Y-%m-%d}.html",
                    filetypes=[("Printable page (HTML)", "*.html"), ("Spreadsheet (CSV)", "*.csv")])
            if not path:
                return
            u = svc["units"]
            try:
                if path.lower().endswith(".csv"):
                    import csv as _csv
                    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                        w = _csv.writer(fh)
                        w.writerow(["Date", f"Odometer ({u})", "Item", "Note", "Checklist"])
                        for e in reversed(svc["history"]):
                            w.writerow([e.when.isoformat(), "" if e.odo is None else e.odo, e.item, e.note,
                                        "\n".join(x[2:] for x in _svc.checks_lines(e.checks))])
                else:
                    import html as _h
                    odo = svc_odo_value()
                    rows = []
                    for it in svc["items"]:
                        d = _svc.due(it, odo, today, u)
                        made = _svc.dot_date(it.dot)
                        rows.append("<tr class='{}'><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                            d.state, _h.escape(it.name),
                            _h.escape(" · ".join(x for x in (it.details, f"made {made:%b %Y} (DOT {it.dot})" if made else "") if x)).replace("\n", "<br>"),
                            _h.escape(" · ".join(x for x in (f"{it.done_odo:,} {u}" if it.done_odo is not None else "",
                                                             f"{it.done_date:%d %b %Y}" if it.done_date else "") if x) or "—"),
                            _h.escape(" or ".join(x for x in (f"{it.every_odo:,} {u}" if it.every_odo else "",
                                                              f"{it.every_months} months" if it.every_months else "") if x) or "—"),
                            _h.escape(" or ".join(x for x in (f"{d.due_odo:,} {u}" if d.due_odo is not None else "",
                                                              f"{d.due_date:%d %b %Y}" if d.due_date else "") if x) or "—"),
                            _h.escape("OK" if d.state == "ok" else d.text[:1].upper() + d.text[1:])))
                    def note_html(e):
                        h_ = _h.escape(e.note).replace("\n", "<br>")
                        if e.checks:
                            done = _svc.decode_checks(e.checks)
                            h_ += ("<br>" if h_ else "") + f"<b>Lotus checklist — {len(done)} of " \
                                f"{len(_svc.LOTUS_CHECKS)} done</b><ul class='ck'>" + "".join(
                                f"<li>{_h.escape(x)}</li>" for x in _svc.checks_lines(e.checks)) + "</ul>"
                        return h_
                    hist = "".join("<tr><td>{}</td><td class='n'>{}</td><td>{}</td><td>{}</td></tr>".format(
                        f"{e.when:%d %b %Y}", "" if e.odo is None else f"{e.odo:,}", _h.escape(e.item), note_html(e))
                        for e in reversed(svc["history"]))
                    page = f"""<!doctype html><html><head><meta charset="utf-8"><title>Service record</title>
<style>
body{{font:14px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1d2330;background:#fff;margin:32px auto;max-width:980px;padding:0 16px}}
h1{{font-size:24px;margin:0 0 4px}} h2{{font-size:17px;margin:28px 0 8px}} .sub{{color:#5b6475;margin:0 0 8px}}
table{{border-collapse:collapse;width:100%}} th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #e3e6ec;vertical-align:top}}
th{{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:#5b6475}} td.n{{text-align:right;font-variant-numeric:tabular-nums}}
ul.ck{{margin:4px 0 0;padding-left:0;list-style:none;font-size:12.5px;color:#3a4252}}
tr.overdue td:last-child{{color:#b42318;font-weight:600}} tr.soon td:last-child{{color:#a15c00;font-weight:600}}
@media print{{body{{margin:0}} h2{{break-after:avoid}} tr{{break-inside:avoid}}}}
</style></head><body>
<h1>Service record</h1>
<p class="sub">Exported {today:%d %B %Y}{f" · odometer {int(round(odo)):,} {u}" if odo is not None else ""} · from GARW Genie</p>
<h2>Service items</h2>
<table><tr><th>Item</th><th>Details</th><th>Last done</th><th>Every</th><th>Next due</th><th>Status</th></tr>{''.join(rows) or '<tr><td colspan=6>No items.</td></tr>'}</table>
<h2>History</h2>
<table><tr><th>Date</th><th style="text-align:right">Odometer ({u})</th><th>Item</th><th>Note</th></tr>{hist or '<tr><td colspan=4>No services recorded yet.</td></tr>'}</table>
{"<script>window.addEventListener('load',function(){setTimeout(function(){window.print()},300)})</script>" if to_print else ""}
</body></html>"""
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(page)
            except OSError as e:
                messagebox.showerror(APP_NAME, f"Couldn't save the service record:\n{e}", parent=parent)
                return
            log("Service: record opened to print." if to_print else f"Service: record exported to {path}")
            if path.lower().endswith(".html"):
                try:
                    import webbrowser
                    webbrowser.open(Path(path).resolve().as_uri())
                except Exception:                            # noqa: BLE001
                    pass

        def svc_sync_item(name: str, replaced=None) -> None:
            """After the history of `name` changed: the item's last done follows its newest entry when that is newer
            than what the item has, or when the entry that was its last done (`replaced`) was edited."""
            import dataclasses as _dc
            for k, it in enumerate(svc["items"]):
                if it.name.casefold() != name.casefold():
                    continue
                mine = [e for e in svc["history"] if e.item.casefold() == name.casefold()
                        and (e.odo is not None or not it.every_odo)]   # by distance: only entries with a reading
                if not mine:
                    return
                newest = mine[-1]
                was_last = replaced is not None and it.done_date == replaced.when and it.done_odo == replaced.odo
                newer = it.done_date is None or (newest.when, newest.odo or -1) > (it.done_date, it.done_odo or -1)
                if (was_last or newer) and (it.done_date, it.done_odo) != (newest.when, newest.odo):
                    svc["items"][k] = _dc.replace(it, done_date=newest.when, done_odo=newest.odo)
                    svc_save_local()
                    log(f"Service: '{it.name}' last done is now {newest.when:%d %b %Y}"
                        + (f" · {newest.odo:,} {svc['units']}" if newest.odo is not None else "")
                        + " (the newest in its history).")
                return

        def svc_entry_dialog(parent, title: str, entry=None, item: str = "", names=()):
            """Add (entry None) or edit one history entry: item, date, odometer, notes and — for a scheduled service —
            the Lotus checklist. The new HistoryEntry, or None if cancelled."""
            d2 = tk.Toplevel(parent)
            d2.title(title)
            d2.configure(bg=P["bg"])
            d2.transient(parent)
            f2 = ttk.Frame(d2, padding=14)
            f2.pack(fill="both", expand=True)
            u = svc["units"]
            v_item = tk.StringVar(value=entry.item if entry else item)
            v_date = tk.StringVar(value=entry.when.isoformat() if entry else "")
            v_odo = tk.StringVar(value="" if not entry or entry.odo is None else str(entry.odo))
            ttk.Label(f2, text="Item").grid(row=0, column=0, sticky="w", pady=3)
            ttk.Combobox(f2, textvariable=v_item, values=list(names), width=30,
                         state="readonly" if entry else "normal").grid(row=0, column=1, sticky="w", padx=(10, 0),
                                                                       pady=3)
            ttk.Label(f2, text="Date (YYYY-MM-DD)").grid(row=1, column=0, sticky="w", pady=3)
            ttk.Entry(f2, textvariable=v_date, width=16).grid(row=1, column=1, sticky="w", padx=(10, 0), pady=3)
            ttk.Label(f2, text=f"Odometer ({u}, optional)").grid(row=2, column=0, sticky="w", pady=3)
            ttk.Entry(f2, textvariable=v_odo, width=16).grid(row=2, column=1, sticky="w", padx=(10, 0), pady=3)
            ttk.Label(f2, text="Notes (optional)", style="Muted.TLabel").grid(row=3, column=0, columnspan=2,
                                                                              sticky="w", pady=(10, 2))
            note = note_box(f2, height=4)
            note.grid(row=4, column=0, columnspan=2, sticky="we")
            if entry and entry.note:
                note.insert("1.0", entry.note)
            # the checklist, shown while the item is a scheduled service
            holder = ttk.Frame(f2)
            holder.grid(row=5, column=0, columnspan=2, sticky="nsew")
            panel = {"get": None, "for": None}

            def show_checklist(*_a, rebuild=False):
                name_ = _svc.clean_name(v_item.get())
                want = _svc.is_scheduled_service(name_)
                try:
                    before = date_cls.fromisoformat(v_date.get().strip())
                except ValueError:
                    before = None
                if want and (panel["for"] is None or rebuild):
                    keep = panel["get"]() if panel["get"] else (entry.checks if entry else "")
                    if panel["for"] is not None:
                        panel["for"].destroy()
                    # "last:" is the service before this one — none until its date is known
                    prev_e = svc_last_checked(name_, before=before) if before else None
                    fr, get = checklist_panel(holder, initial=keep,
                                              prev=_svc.decode_checks(prev_e.checks) if prev_e else None)
                    fr.pack(fill="both", expand=True, pady=(12, 0))
                    panel.update({"get": get, "for": fr, "date": before})
                elif not want and panel["for"] is not None:
                    panel["for"].destroy()
                    panel.update({"get": None, "for": None})

            def date_changed(*_a):
                try:
                    d_ = date_cls.fromisoformat(v_date.get().strip())
                except ValueError:
                    return
                if panel["for"] is not None and d_ != panel.get("date"):
                    show_checklist(rebuild=True)
            v_item.trace_add("write", show_checklist)
            v_date.trace_add("write", date_changed)
            show_checklist()
            out = {}

            def ok():
                name_ = _svc.clean_name(v_item.get())
                if not name_:
                    messagebox.showerror(APP_NAME, "Give the item.", parent=d2)
                    return
                try:
                    when = date_cls.fromisoformat(v_date.get().strip())
                except ValueError:
                    messagebox.showerror(APP_NAME, "Give the date as YYYY-MM-DD, e.g. 2025-04-18.", parent=d2)
                    return
                if when > datetime.now().date():
                    messagebox.showerror(APP_NAME, "That date is in the future.", parent=d2)
                    return
                t = v_odo.get().strip().replace(",", "")
                if t and not re.fullmatch(r"\d+(\.\d+)?", t):
                    messagebox.showerror(APP_NAME, f"'{t}' isn't a number.", parent=d2)
                    return
                o_ = int(round(float(t))) if t else None
                moved = entry is None or (when, o_) != (entry.when, entry.odo)
                if o_ is not None and moved:
                    if entry is not None:            # its own old reading isn't a reason to warn
                        svc["history"] = [x for x in svc["history"] if x != entry]
                    try:
                        good = svc_odo_suspect(float(o_), d2, when)
                    finally:
                        if entry is not None:
                            svc["history"] = _svc.merge_history(svc["history"], [entry])
                    if not good:
                        return
                out["e"] = _svc.HistoryEntry(when=when, odo=o_, item=name_,
                                             note=_svc.clean_note(note.get("1.0", "end")),
                                             checks=panel["get"]() if panel["get"] else "")
                d2.destroy()
            b2 = ttk.Frame(f2)
            b2.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
            ttk.Button(b2, text="Cancel", command=d2.destroy).pack(side="right")
            ttk.Button(b2, text="Save" if entry else "Add", style="Accent.TButton", command=ok).pack(side="right",
                                                                                                padx=(0, 6))
            d2.bind("<Escape>", lambda _e: d2.destroy())
            d2.grab_set()
            d2.wait_window()
            return out.get("e")

        def svc_history():
            """Every service done, newest first — all items, or one."""
            dlg = tk.Toplevel(root)
            dlg.title("Service history")
            dlg.configure(bg=P["bg"])
            dlg.transient(root)
            dlg.geometry(f"+{root.winfo_rootx() + 140}+{root.winfo_rooty() + 120}")
            frm = ttk.Frame(dlg, padding=14)
            frm.pack(fill="both", expand=True)
            top = ttk.Frame(frm)
            top.pack(fill="x")
            ttk.Label(top, text="Show:").pack(side="left")
            names = sorted({e.item for e in svc["history"]} | {it.name for it in svc["items"]}, key=str.lower)
            sel = svc_selected()
            show = tk.StringVar(value=svc["items"][sel].name if sel is not None else "All items")
            cb = ttk.Combobox(top, textvariable=show, values=["All items"] + names, state="readonly", width=28)
            cb.pack(side="left", padx=(6, 0))
            count = ttk.Label(top, style="Muted.TLabel")
            count.pack(side="right")
            tv = ttk.Treeview(frm, columns=("date", "odo", "item", "note"), show="headings", height=8,
                              selectmode="browse")
            for c, t, w in (("date", "Date", 110), ("odo", f"Odometer ({svc['units']})", 120),
                            ("item", "Item", 200), ("note", "Note", 360)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w", stretch=(c == "note"))
            tv.pack(fill="both", expand=True, pady=(8, 0))
            # the selected service in full: its notes and, for a scheduled service, the checklist
            dbox = ttk.Frame(frm)
            dbox.pack(fill="both", expand=True, pady=(6, 0))
            detail = tk.Text(dbox, height=12, wrap="word", bg=P["field"], fg=P["text"], relief="flat",
                             highlightthickness=0, font="TkDefaultFont", padx=8, pady=6, state="disabled")
            dsb = ttk.Scrollbar(dbox, orient="vertical", command=detail.yview)
            detail.configure(yscrollcommand=dsb.set)
            detail.pack(side="left", fill="both", expand=True)
            dsb.pack(side="right", fill="y")
            shown: List = []

            def show_detail(_e=None):
                s_ = tv.selection()
                detail.configure(state="normal")
                detail.delete("1.0", "end")
                if s_ and s_[0] != "none":
                    e = shown[int(s_[0])]
                    head = f"{e.when:%d %b %Y}" + (f" · {e.odo:,} {svc['units']}" if e.odo is not None else "") \
                        + f" · {e.item}"
                    lines = [head]
                    if e.note:
                        lines += ["", e.note]
                    if e.checks:
                        done = _svc.decode_checks(e.checks)
                        lines += ["", f"Lotus checklist — {len(done)} of {len(_svc.LOTUS_CHECKS)} done:"]
                        lines += _svc.checks_lines(e.checks)
                        missed = [w for op, _sc, w in _svc.LOTUS_CHECKS if op not in done]
                        if missed:
                            lines += ["Not ticked: " + "; ".join(missed)]
                    detail.insert("1.0", "\n".join(lines))
                else:
                    detail.insert("1.0", "Select a service to see its notes and checklist.")
                detail.configure(state="disabled")
            tv.bind("<<TreeviewSelect>>", show_detail)

            def fill(_e=None):
                names[:] = sorted({e.item for e in svc["history"]} | {it.name for it in svc["items"]}, key=str.lower)
                cb.configure(values=["All items"] + names)
                tv.delete(*tv.get_children())
                shown[:] = [e for e in reversed(svc["history"]) if show.get() in ("All items", e.item)]
                for k, e in enumerate(shown):
                    n_checks = len(_svc.decode_checks(e.checks))
                    note = _svc.note_first_line(e.note)
                    if n_checks:
                        note = f"✓ {n_checks}/{len(_svc.LOTUS_CHECKS)} checks" + (f" · {note}" if note else "")
                    tv.insert("", "end", iid=str(k), values=(f"{e.when:%d %b %Y}",
                                                              "" if e.odo is None else f"{e.odo:,}", e.item, note))
                if not shown:
                    tv.insert("", "end", iid="none", values=("", "", "No services recorded yet",
                                                             "Done today adds one; Add a past service… fills in older ones"))
                count.configure(text=f"{len(shown)} service{'s' if len(shown) != 1 else ''}")
                show_detail()

            def add_past():
                name = "" if show.get() == "All items" else show.get()
                e = svc_entry_dialog(dlg, "Add a past service", item=name, names=names)
                if e is None:
                    return
                svc_record(e)
                svc_sync_item(e.item)
                fill()
                svc_fill(svc_selected())

            def edit_entry():
                s_ = tv.selection()
                if not s_ or s_[0] == "none":
                    messagebox.showinfo(APP_NAME, "Pick the entry to edit first.", parent=dlg)
                    return
                old = shown[int(s_[0])]
                new = svc_entry_dialog(dlg, "Edit service entry", entry=old, names=names)
                if new is None or new == old:
                    return
                svc["history"] = [x for x in svc["history"] if x != old]
                svc["removed"].add(hist_key(old))           # (so the GARW's copy doesn't bring the old one back)
                svc_save_removed()
                svc_record(new)
                svc_sync_item(new.item, replaced=old)
                fill()
                svc_fill(svc_selected())

            def remove():
                s_ = tv.selection()
                if not s_ or s_[0] == "none":
                    return
                e = shown[int(s_[0])]
                is_last = any(it.name == e.item and it.done_date == e.when and it.done_odo == e.odo
                              for it in svc["items"])
                prev = [x for x in svc["history"] if x.item == e.item and x != e]
                undo = ""
                if is_last:
                    undo = ("\n\nIt's the item's last service, so its last done goes back to "
                            + (f"{prev[-1].when:%d %b %Y}" + (f" · {prev[-1].odo:,} {svc['units']}"
                                                             if prev[-1].odo is not None else "") if prev
                               else "not recorded") + ".")
                if not messagebox.askyesno(APP_NAME, f"Remove this entry from the history?\n\n{e.when:%d %b %Y} · "
                                           f"{e.item}" + (f" · {e.odo:,} {svc['units']}" if e.odo is not None else "")
                                           + undo, parent=dlg):
                    return
                svc["history"] = [x for x in svc["history"] if x != e]
                svc["removed"].add(hist_key(e))
                svc_save_removed()
                svc_save_history()
                # undo: if that entry was the item's last service, its last-done goes back to the one before it
                import dataclasses as _dc
                for k, it in enumerate(svc["items"]):
                    if it.name == e.item and it.done_date == e.when and it.done_odo == e.odo:
                        prev = [x for x in svc["history"] if x.item == e.item]
                        p_ = prev[-1] if prev else None
                        svc["items"][k] = _dc.replace(it, done_date=p_.when if p_ else None,
                                                      done_odo=p_.odo if p_ else None)
                        log(f"Service: '{it.name}' last done set back to "
                            + (f"{p_.when:%d %b %Y}" + (f" · {p_.odo:,} {svc['units']}" if p_.odo is not None else "")
                               if p_ else "not recorded") + ".")
                        svc_save_local()
                fill()
                svc_fill(svc_selected())

            bar = ttk.Frame(frm)
            bar.pack(fill="x", pady=(8, 0))
            ttk.Button(bar, text="Add a past service…", command=add_past).pack(side="left")
            ttk.Button(bar, text="Edit entry…", command=edit_entry).pack(side="left", padx=(6, 0))
            ttk.Button(bar, text="Remove entry", command=remove).pack(side="left", padx=(6, 0))
            ttk.Button(bar, text="Print…", command=lambda: svc_export(dlg, to_print=True)).pack(side="left",
                                                                                              padx=(18, 0))
            ttk.Button(bar, text="Export…", command=lambda: svc_export(dlg)).pack(side="left", padx=(6, 0))
            ttk.Button(bar, text="Close", command=dlg.destroy).pack(side="right")
            ttk.Label(frm, style="Muted.TLabel", wraplength=760, justify="left",
                      text="Every service of each item: each Done today, the last done of items you add or edit, and "
                           "past services you add here. Remove entry deletes a mistake; removing an item's latest "
                           "service also sets its last done back to the one before. Kept on this computer and, with "
                           f"Save to GARW, on the unit as {_svc.HISTORY_FILE} so it travels with the car (the IC7 "
                           "doesn't read it).").pack(anchor="w", pady=(8, 0))
            cb.bind("<<ComboboxSelected>>", fill)
            tv.bind("<Double-1>", lambda _e: edit_entry())
            fill()

        def svc_remove():
            i = svc_selected()
            if i is None:
                return
            if messagebox.askyesno(APP_NAME, f"Remove '{svc['items'][i].name}' from the list?", parent=root):
                del svc["items"][i]
                svc_changed()

        def svc_units_changed(_e=None):
            new = svc_units.get()
            old = svc["units"]
            if new == old:
                return
            svc["items"] = _svc.convert_units(svc["items"], old, new)
            svc["history"] = _svc.convert_history(svc["history"], old, new)
            k = _svc.KM_PER_MI if new == "km" else 1 / _svc.KM_PER_MI
            conv = set()
            for r in svc["removed"]:                 # the removed entries' odometer readings, in the new unit too
                f = r.split("|", 3)
                if len(f) == 4 and f[1] not in ("", "None"):
                    try:
                        f[1] = str(int(round(int(f[1]) * k)))
                    except ValueError:
                        pass
                conv.add("|".join(f))
            svc["removed"] = conv
            svc_save_removed()
            svc["units"] = new
            svc_save_history()
            odo = svc_odo_value()
            if odo is not None:
                svc_odo.set(str(int(round(odo * (_svc.KM_PER_MI if new == "km" else 1 / _svc.KM_PER_MI)))))
            log(f"Service: distances converted to {new} (set this to the unit your IC7 shows).")
            svc_changed()

        def svc_odo_changed(*_a):
            cfg["service_odo"] = svc_odo.get().strip()
            try:
                save_config(cfg)
            except OSError:
                pass
            svc_fill(svc_selected())

        def svc_read():
            def worker():
                if not gui_preflight():
                    raise RuntimeError(f"GARW device not reachable at {HOST}. Join Wi-Fi '{TARGET_SSID}' first.")
                with IC7Device(log, confirm) as dev:
                    raw = dev.read_text_file(_svc.SERVICE_FILE)
                    raw_hist = dev.read_text_file(_svc.HISTORY_FILE)
                odo = unit_odometer(HOST)
                if odo is not None:
                    ui(lambda: svc_apply_unit_odo(odo))
                else:
                    log("Service: the GARW didn't give its odometer (it needs IC7 6.13 or later, and gives 0 for a "
                        "moment after start-up) — type it in, or read again.")
                if raw_hist:
                    ui(lambda: log(f"Service: {svc_merge_remote_history(raw_hist)} new history entr(ies) from the GARW."))
                ui(lambda: (svc_set_hist_synced(raw_hist), svc_fill(svc_selected())))
                if raw is None:
                    log(f"Service: the GARW has no {_svc.SERVICE_FILE} yet — add items here and Save to GARW.")
                    return
                text = raw.decode("utf-8", "replace")

                def apply():
                    if svc["items"] and svc_text_hash(text) != svc_text_hash(svc_text()) and not messagebox.askyesno(
                            APP_NAME, "Replace the list here with the one on the GARW?", parent=root):
                        return
                    old_units = svc["units"]
                    svc["units"], svc["items"] = _svc.parse_service(text)
                    if svc["units"] != old_units:
                        svc["history"] = _svc.convert_history(svc["history"], old_units, svc["units"])
                        svc_save_history()
                        o = svc_odo_value()
                        if o is not None:
                            svc_odo.set(str(int(round(o * (_svc.KM_PER_MI if svc["units"] == "km"
                                                             else 1 / _svc.KM_PER_MI)))))
                    svc_seed_history()
                    svc_merge_duplicates()
                    svc_units.set(svc["units"])
                    svc["synced"] = svc_text_hash(svc_text())
                    cfg["service_synced"] = svc["synced"]
                    svc_set_hist_synced(raw_hist)        # (again: the list may have switched mi / km)
                    save_config(cfg)
                    svc_changed()
                    log(f"Service: read {len(svc['items'])} item(s) from the GARW.")
                ui(apply)
            start(worker)

        def svc_write():
            text = svc_text()

            def worker():
                if not gui_preflight():
                    raise RuntimeError(f"GARW device not reachable at {HOST}. Join Wi-Fi '{TARGET_SSID}' first.")
                with IC7Device(log, confirm) as dev:
                    if not dev._remote_exists("/opt/IC7"):
                        raise RuntimeError("This GARW has no /opt/IC7 folder (firmware 5 or later is needed).")
                    raw = dev.read_text_file(_svc.SERVICE_FILE)
                    if raw is not None:
                        there = svc_text_hash(raw.decode("utf-8", "replace"))
                        if there not in (svc["synced"], svc_text_hash(text)) and not confirm(
                                APP_NAME, "The service list on the GARW has changed since it was last read or saved "
                                          "here. Replace it with this one?"):
                            log("Service: not saved — the GARW's list was kept.")
                            return
                    dev.write_text_file(_svc.SERVICE_FILE, text.encode("utf-8"), "service reminders")
                    # the history: the unit's entries folded in (nothing on either side is lost), then saved there
                    raw_hist = dev.read_text_file(_svc.HISTORY_FILE)
                    box = {}
                    ev = threading.Event()

                    def merge_on_ui():
                        try:
                            svc_merge_remote_history(raw_hist)
                            box["text"] = _svc.format_history(svc["units"], svc["history"])
                        finally:
                            ev.set()
                    ui(merge_on_ui)
                    ev.wait(10)
                    if box.get("text") and (svc["history"] or raw_hist):
                        dev.write_text_file(_svc.HISTORY_FILE, box["text"].encode("utf-8"), "service history")

                def done():
                    svc["synced"] = svc_text_hash(text)
                    cfg["service_synced"] = svc["synced"]
                    if box.get("text"):
                        svc["hist_synced"] = svc_text_hash(box["text"])
                        cfg["service_hist_synced"] = svc["hist_synced"]
                    save_config(cfg)
                    svc_fill(svc_selected())
                    svc_offer_dash("saved")
                ui(done)
            start(worker)

        def svc_apply_unit_odo(res) -> Optional[int]:
            """The unit's odometer ((km, dash units) from unit_odometer) into 'Odometer now', in the list's units.
            Returns the whole-number reading, or None."""
            if not res:
                return None
            km, dash_units = res
            v = km if svc["units"] == "km" else km / _svc.KM_PER_MI
            reading = int(round(v))
            if dash_units and dash_units != svc["units"] and not svc.get("units_hinted"):
                svc["units_hinted"] = True       # once: the list's distances should be in what the dash shows
                log(f"Service: the dash shows {'miles' if dash_units == 'mi' else 'km'} but the service list is in "
                    f"{svc['units']} — switch it next to 'Odometer now' if you want them to match.")
            if svc_odo.get().strip().replace(",", "") != str(reading):
                svc_odo.set(str(reading))
                log(f"Service: odometer from the GARW — {reading:,} {svc['units']}.")
            return reading
        svc_hooks["unit_odo"] = svc_apply_unit_odo

        def svc_fetch_unit_odo(then=None) -> None:
            """When the GARW is connected: read its odometer in the background, put it in 'Odometer now', then
            then(reading) on the UI thread (reading None when the unit didn't give one)."""
            if not mon.get("unit"):
                return
            def worker():
                res = unit_odometer(HOST, timeout=3)
                ui(lambda: (lambda r: then(r) if then else None)(svc_apply_unit_odo(res)))
            threading.Thread(target=worker, daemon=True).start()

        def svc_on_connect():
            """The GARW just connected: if the list or history here has changes the unit doesn't have, ask to save
            them (once per change — a 'No' isn't asked again until something changes); then the ServiceDash offer."""
            if state["busy"]:                    # after the unit has been read
                root.after(800, svc_on_connect)
                return
            list_changed, hist_changed = svc_unsaved()
            h = svc_text_hash(svc_text()) + svc_hist_hash()      # what's here now, list and history
            if not (list_changed or hist_changed) or svc.get("declined_save") == h:
                svc_offer_dash("connected")
                return
            n = len(svc["items"])
            what = ("Your service list" + (" and history have" if hist_changed else " has") if list_changed
                    else "Your service history has")
            if messagebox.askyesno(
                    APP_NAME, what + " changes the GARW doesn't have"
                              + ((f" ({n} item{'s' if n != 1 else ''})." if n else " (all items removed).")
                                 if list_changed else " (a note, checklist or entry edited, added or removed).")
                              + "\n\nSave to the GARW now? The IC7's reminders and ServiceDash use the list on the "
                                "unit, and the history travels with the car.", parent=root):
                svc_write()                      # (asks first if the unit's list was changed elsewhere)
            else:
                svc["declined_save"] = h
                log("Service: not saved — the GARW keeps its older copy until Save to GARW.")
                svc_offer_dash("connected")
        svc_hooks["on_connect"] = svc_on_connect

        svc_units_cb.bind("<<ComboboxSelected>>", svc_units_changed)
        svc_odo.trace_add("write", svc_odo_changed)
        svc_btn_done.configure(command=svc_done)
        svc_btn_edit.configure(command=svc_edit)
        svc_btn_del.configure(command=svc_remove)
        svc_btn_hist.configure(command=svc_history)
        svc_btn_read.configure(command=svc_read)
        svc_btn_save.configure(command=svc_write)
        svc_tv.bind("<Double-1>", lambda _e: svc_edit())
        if not svc_odo.get().strip() and svc_last_odo() is not None:
            svc_odo.set(str(svc_last_odo()))      # the latest reading on record, until a newer one is typed
        svc_fill()

    def install_packages(pkgs: List[DashPackage], origin: str, note: str = ""):
        """Shared install path for zip and GitHub sources. `note` is added to the closing message."""
        warnings = [w for p in pkgs for w in p.warnings]
        if warnings and not confirm(APP_NAME, "There are validation warnings:\n\n"
                                    + "\n".join(warnings) + "\n\nInstall anyway?"):
            raise UploadAborted("Install cancelled.")
        log("=" * 60)
        log(f"Installing {len(pkgs)} dash(es) from {origin}: " + ", ".join(p.label for p in pkgs))
        if not gui_preflight():
            raise RuntimeError(f"GARW device not reachable at {HOST}. Join Wi-Fi '{TARGET_SSID}' first.")
        with IC7Device(log, confirm, set_progress) as dev:
            dev.check_version()
            dev.upload_all(pkgs)
            refresh_installed(dev)
            apply_after(dev)
        log("Done.")
        tail = {"restart": "\n\nThe GARW binary was restarted.", "reboot": "\n\nThe unit is rebooting.", "none": ""}[after_mode()]
        ui(lambda: messagebox.showinfo(
            APP_NAME, f"Installed to {LIBRARY_DIR}/:\n  " + "\n  ".join(p.label for p in pkgs) + tail
            + (f"\n\n{note}" if note else ""), parent=root))

    # ---------- Install dashes from a .zip (button on the Device Dashes tab) ----------
    def install_zip(path: str):
        """Validate a dash zip and, after one confirmation that lists what's inside, install it."""
        path = (path or "").strip().strip('"')
        if not path or not os.path.isfile(path):
            return
        if path.lower().endswith(".enc"):
            return install_enc(path)
        try:
            pkgs = validate_zip(path)
        except ValidationError as e:
            log(f"Validation failed: {e}")
            messagebox.showerror(APP_NAME, f"{os.path.basename(path)} isn't a dash zip the device can use:\n\n{e}", parent=root)
            return
        warnings = [w for p in pkgs for w in p.warnings]
        log(f"Validated {os.path.basename(path)}: " + ", ".join(f"{p.name} ({len(p.files)} files)" for p in pkgs))
        for n in (n for p in pkgs for n in p.notes):
            log(f"  note: {n}")
        for w in warnings:
            log(f"  warning: {w}")
        existing = [p.name for p in pkgs if p.name in installed]
        msg = (f"{os.path.basename(path)} contains {len(pkgs)} dash{'es' if len(pkgs) != 1 else ''}:\n\n  "
               + "\n  ".join(f"{p.name}  ({len(p.files)} file{'s' if len(p.files) != 1 else ''})"
                               + ("   — replaces the one on the device" if p.name in existing else "") for p in pkgs))
        if warnings:
            msg += "\n\n⚠ " + "\n⚠ ".join(warnings)
        msg += f"\n\nInstall to {LIBRARY_DIR}/ ?"
        if not messagebox.askyesno("Install dashes from zip?", msg, icon="warning" if (warnings or existing) else "question", parent=root):
            log("Install cancelled.")
            return
        start(lambda: install_packages(pkgs, os.path.basename(path)))

    def install_enc(path: str):
        """An encrypted add-on dash: uploaded unchanged into the library (not unzipped, not validated)."""
        fname = os.path.basename(path)
        if not messagebox.askyesno("Install add-on?", f"Copy {fname} ({os.path.getsize(path):,} bytes) into {LIBRARY_DIR}/ on the device?",
                                   parent=root):
            log("Install cancelled.")
            return

        def worker():
            log("=" * 60)
            log(f"Installing add-on {fname}")
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}. Join Wi-Fi '{TARGET_SSID}' first.")
            with IC7Device(log, confirm, set_progress) as dev:
                dev.check_version()
                name = dev.upload_enc(path)
                refresh_installed(dev)
                apply_after(dev)
            log("Done.")
            tail = {"restart": "\n\nThe GARW binary was restarted.", "reboot": "\n\nThe unit is rebooting.", "none": ""}[after_mode()]
            ui(lambda: messagebox.showinfo(APP_NAME, f"Installed to {LIBRARY_DIR}/:\n  {name}.enc" + tail, parent=root))
        start(worker)

    def do_install_zip():
        path = filedialog.askopenfilename(title="Select a dash .zip or an encrypted add-on .enc",
                                          filetypes=[("Dash .zip or add-on .enc", "*.zip *.enc"), ("Zip files", "*.zip"),
                                                     ("Encrypted add-ons", "*.enc"), ("All files", "*.*")], parent=root)
        if path:
            install_zip(path)

    # ---------- scrolling tab pages ----------
    # Every tab can scroll (both ways; the bars appear only when the window is too small to show it all), so
    # low-resolution screens still reach every button. The notebook page stays the page — the tab-switching
    # and device-lock code refers to it — and the tab's content is built in a body frame inside a canvas.
    # While a body is smaller than the window it is stretched to fill it, so layouts expand exactly as before.
    _OWN_SCROLL = (tk.Text, tk.Listbox, tk.Canvas, ttk.Treeview)

    def scroll_page(page):
        cv = tk.Canvas(page, bg=P["panel"], highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(page, orient="vertical", command=cv.yview)
        hsb = ttk.Scrollbar(page, orient="horizontal", command=cv.xview)
        cv.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        cv.grid(row=0, column=0, sticky="nsew")
        page.rowconfigure(0, weight=1)
        page.columnconfigure(0, weight=1)
        body = ttk.Frame(cv)
        win = cv.create_window((0, 0), window=body, anchor="nw")

        def min_size():
            """The smallest the tab can usefully be. Lists and text boxes in stretching rows/columns may shrink
            (to a few lines); buttons, labels and fields keep their natural size — including ones that span
            several columns, like a row of buttons. Scrolling only starts below this, so a slightly short
            window just gets shorter lists, but nothing is ever cut off without a scrollbar."""
            def pad(v):
                nums = [int(float(x)) for x in re.findall(r"-?\d+(?:\.\d+)?", str(v if v is not None else 0))]
                return sum(nums) if len(nums) > 1 else 2 * (nums[0] if nums else 0)

            def give(w, horizontal):
                best, stack = 0, [w]
                while stack:
                    x = stack.pop()
                    if isinstance(x, _OWN_SCROLL) and x is not cv:
                        best = max(best, (x.winfo_reqwidth() - 220) if horizontal else (x.winfo_reqheight() - 90))
                    else:
                        stack.extend(x.winfo_children())
                return max(best, 0)

            def axis(horizontal):
                key, skey = ("column", "columnspan") if horizontal else ("row", "rowspan")
                conf = body.columnconfigure if horizontal else body.rowconfigure
                size = (lambda w: w.winfo_reqwidth()) if horizontal else (lambda w: w.winfo_reqheight())
                pk = "padx" if horizontal else "pady"
                single, spans = {}, []
                for w in body.grid_slaves():
                    gi = w.grid_info()
                    a, n = int(gi[key]), int(gi.get(skey, 1))
                    cells = range(a, a + n)
                    stretch = any(int(conf(c)["weight"]) > 0 for c in cells)
                    need = size(w) + pad(gi.get(pk)) - (give(w, horizontal) if stretch else 0)
                    if n == 1:
                        single[a] = max(single.get(a, 0), need)
                    else:
                        spans.append((set(cells), need))
                total = sum(single.values())
                for cells, need in spans:
                    total = max(total, need + sum(v for c, v in single.items() if c not in cells))
                return total

            return (min(axis(True) + 16, body.winfo_reqwidth()), min(axis(False) + 8, body.winfo_reqheight()))

        def resize(_e=None):
            cw, ch = cv.winfo_width(), cv.winfo_height()
            try:
                bw, bh = min_size()
                # optional side panels (dash previews) step aside on narrow windows rather than forcing a
                # sideways scroll, and come back once there is room
                hidden = body._collapsed            # 0, or the width the tab needed with the panels shown
                if body._collapse and not hidden and bw > cw > 1:
                    for w in body._collapse:
                        w.grid_remove()
                    body._collapsed = bw
                    body._peek(True)
                    body.update_idletasks()
                    bw, bh = min_size()
                elif hidden and cw >= hidden + 24:   # clear margin, so it can't flip back and forth
                    for w in body._collapse:
                        w.grid()
                    body._collapsed = 0
                    body._peek(False)
                    body.update_idletasks()
                    bw, bh = min_size()
            except Exception:                       # never let layout maths break the tab
                bw, bh = body.winfo_reqwidth(), body.winfo_reqheight()
            # Decide both bars from the space the page has *without* them, so showing one can't flip the other
            # (or itself) back and forth.
            sbw = 14
            full_w = cw + (vsb.winfo_width() if vsb.winfo_ismapped() else 0)
            full_h = ch + (hsb.winfo_height() if hsb.winfo_ismapped() else 0)
            need_v = bh > full_h
            need_h = bw > full_w - (sbw if need_v else 0)
            need_v = bh > full_h - (sbw if need_h else 0)
            view_w = full_w - (sbw if need_v else 0)
            view_h = full_h - (sbw if need_h else 0)
            cv.itemconfigure(win, width=max(view_w, bw), height=max(view_h, bh))
            cv.configure(scrollregion=(0, 0, max(view_w, bw), max(view_h, bh)))
            for bar, need, kw, reset in ((vsb, need_v, dict(row=0, column=1, sticky="ns"), cv.yview_moveto),
                                         (hsb, need_h, dict(row=1, column=0, sticky="ew"), cv.xview_moveto)):
                if need:
                    if not bar.winfo_ismapped():
                        bar.grid(**kw)
                elif bar.winfo_ismapped() or bar.winfo_manager():
                    bar.grid_remove()
                    reset(0)
        last = {"v": None}

        def settle(_e=None):
            # run now, and once more when Tk has finished laying out: the canvas size it reports during a
            # window resize can lag a step behind, which left a stale size with no scrollbar
            resize()
            key = (cv.winfo_width(), cv.winfo_height(), body.winfo_reqwidth(), body.winfo_reqheight())
            if key != last["v"]:
                last["v"] = key
                cv.after(80, resize)
        body.bind("<Configure>", settle, add="+")
        cv.bind("<Configure>", settle, add="+")
        page.bind("<Configure>", settle, add="+")
        body._page_canvas = cv
        body._collapse, body._collapsed = (), 0

        # When the preview has stepped aside, a small "Preview" tab at the top right brings it up as a panel
        # floating over the page, with a button to put it away again.
        peek = {"btn": None, "panel": None}

        def close_panel():
            if peek["panel"] is not None:
                try:
                    peek["panel"].destroy()
                except tk.TclError:
                    pass
                peek["panel"] = None
            if peek["btn"] is not None and body._collapsed:
                peek["btn"].place(relx=1.0, x=-(vsb.winfo_width() if vsb.winfo_ismapped() else 0) - 4, y=4,
                                  anchor="ne")
                peek["btn"].lift()

        def open_panel():
            close_panel()
            src = next((w for w in body._collapse if hasattr(w, "_add_view")), None)
            if src is None:
                return
            # On the window, not the page, so it may hang down over the log on a short screen; sized to what
            # is left below the top of the page (an 800×480 dash keeps its 5:3 shape).
            top = page.winfo_toplevel()
            avail_h = top.winfo_height() - (page.winfo_rooty() - top.winfo_rooty()) - 12
            avail_w = page.winfo_width() - 40
            iw = int(max(160, min(PREVIEW_W, avail_w, (avail_h - 92) * 5 / 3)))
            ih = int(iw * 3 / 5)
            panel = tk.Frame(top, bg=P["panel"], highlightthickness=1, highlightbackground=P["accent"], bd=0)
            head = ttk.Frame(panel, padding=(8, 6, 6, 0))
            head.pack(fill="x")
            ttk.Label(head, text="Preview", style="Muted.TLabel").pack(side="left")
            ttk.Button(head, text="Hide preview  ▸", command=close_panel).pack(side="right")
            inner = ttk.Frame(panel, padding=(8, 6, 8, 8))
            inner.pack()
            src._add_view(inner, iw, ih)
            panel.place(in_=page, relx=1.0, x=-(vsb.winfo_width() if vsb.winfo_ismapped() else 0) - 4, y=4,
                        anchor="ne")
            panel.lift()
            peek["panel"] = panel
            if peek["btn"] is not None:
                peek["btn"].place_forget()

        def set_peek(collapsed: bool):
            if not any(hasattr(w, "_add_view") for w in body._collapse):
                return
            if collapsed:
                if peek["btn"] is None:
                    peek["btn"] = ttk.Button(page, text="◂  Show preview", command=open_panel)
                if peek["panel"] is None:
                    peek["btn"].place(relx=1.0, x=-(vsb.winfo_width() if vsb.winfo_ismapped() else 0) - 4, y=4,
                                      anchor="ne")
                    peek["btn"].lift()
            else:
                if peek["panel"] is not None:
                    peek["panel"].destroy()
                    peek["panel"] = None
                if peek["btn"] is not None:
                    peek["btn"].place_forget()
        body._peek = set_peek
        body._peek_state = peek
        return body

    def finish_page(page, body, collapse=()):
        """After a tab is built: mouse-wheel scrolling (except over widgets that scroll themselves) and
        full-width hint text that re-wraps to the window instead of forcing a minimum width."""
        cv = body._page_canvas
        body._collapse = tuple(collapse)

        def wheel(e):
            horizontal = bool(getattr(e, "state", 0) & 0x1)
            step = -1 if (getattr(e, "delta", 0) > 0 or getattr(e, "num", 0) == 4) else 1
            if horizontal and body.winfo_width() > cv.winfo_width() + 1:
                cv.xview_scroll(step, "units")
            elif not horizontal and body.winfo_height() > cv.winfo_height() + 1:
                cv.yview_scroll(step, "units")

        def bind(w):
            if isinstance(w, _OWN_SCROLL) and w is not cv:
                return
            for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                w.bind(ev, wheel, add="+")
            for c in w.winfo_children():
                bind(c)
        bind(cv)
        # never wider than designed — only narrower when the window is
        wide = [(w, int(str(w.cget("wraplength") or 0) or 0)) for w in _walk_widgets(body) if isinstance(w, ttk.Label)]
        wide = [(w, wl) for w, wl in wide if wl >= 600]
        if wide:
            page.bind("<Configure>", lambda e: [w.configure(wraplength=min(wl, max(320, e.width - 60)))
                                                for w, wl in wide], add="+")

    def _walk_widgets(w):
        yield w
        for c in w.winfo_children():
            yield from _walk_widgets(c)

    # ---------- Tab 2: GitHub repos ----------
    page_repo, tab_repo = tab_repo, scroll_page(tab_repo)
    rcols = ("repo", "branch", "dash", "latest", "cached", "status")
    repo_tree = ttk.Treeview(tab_repo, columns=rcols, show="headings", selectmode="extended", height=8)
    for c, txt, w in (("repo", "Repository", 180), ("branch", "Branch", 64), ("dash", "Dash", 96),
                      ("latest", "Latest commit", 290), ("cached", "Downloaded", 90), ("status", "Status", 230)):
        repo_tree.heading(c, text=txt)
        repo_tree.column(c, width=w, anchor="center", stretch=False)
    repo_tree.grid(row=0, column=0, columnspan=6, sticky="nsew")
    repo_sb = ttk.Scrollbar(tab_repo, command=repo_tree.yview)
    repo_sb.grid(row=0, column=6, sticky="ns")
    repo_hsb = ttk.Scrollbar(tab_repo, orient="horizontal", command=repo_tree.xview)
    repo_hsb.grid(row=1, column=0, columnspan=6, sticky="ew")
    repo_tree.configure(yscrollcommand=repo_sb.set, xscrollcommand=repo_hsb.set)

    PREVIEW_W, PREVIEW_H = 400, 240   # 800×480 dash at 1:2
    PREVIEW_SIZE = (PREVIEW_W, PREVIEW_H)

    def make_preview(png: Optional[bytes], box_w: int = 0, box_h: int = 0):
        """A PhotoImage scaled to fit PREVIEW_W×PREVIEW_H (or the given box), or None. Tk 8.6 reads PNG
        natively; Pillow (if present) gives smoother scaling than Tk's integer subsample."""
        PREVIEW_W, PREVIEW_H = (box_w or PREVIEW_SIZE[0]), (box_h or PREVIEW_SIZE[1])
        if not png:
            return None
        try:
            try:
                from PIL import Image, ImageTk
                import io
                im = Image.open(io.BytesIO(png)).convert("RGBA")
                k = min(PREVIEW_W / im.width, PREVIEW_H / im.height)   # fit, scaling up small thumbnails too
                im = im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))), Image.LANCZOS)
                return ImageTk.PhotoImage(im)
            except ImportError:
                img = tk.PhotoImage(data=png)
                f = max(1, -(-img.width() // PREVIEW_W), -(-img.height() // PREVIEW_H))
                if f > 1:
                    return img.subsample(f, f)
                z = min(PREVIEW_W // img.width(), PREVIEW_H // img.height())   # integer upscale
                return img.zoom(z, z) if z > 1 else img
        except Exception as e:
            log(f"Preview image could not be decoded: {e}")
            return None

    def preview_panel(parent, blank_text: str):
        """A framed image box with a caption. Returns (frame, set_image(png_bytes|None, caption)).

        The same picture can also be shown in a second place — the pop-out panel used when the window is too
        narrow for the preview beside the list (box._add_view(parent) builds one, kept in step from then on)."""
        box = ttk.Frame(parent, padding=6)
        views = []
        state = {"png": None, "text": blank_text, "caption": ""}

        def paint(view):
            img_lbl, cap, size, keep = view
            photo = make_preview(state["png"], *size) if state["png"] else None
            keep["img"] = photo            # hold a reference or Tk drops it
            if photo:
                img_lbl.configure(image=photo, text="")
            else:
                img_lbl.configure(image="", text=state["text"])
            cap.configure(text=state["caption"])

        def add_view(where, w: int = PREVIEW_W, h: int = PREVIEW_H):
            holder = tk.Frame(where, bg=P["field"], width=w, height=h, highlightthickness=1,
                              highlightbackground=P["line"])
            holder.pack()
            holder.pack_propagate(False)   # fixed box whether it holds text or an image
            img_lbl = tk.Label(holder, bg=P["field"], text=blank_text, fg=P["muted"], font=fonts["ui"],
                               wraplength=w - 30, justify="center")
            img_lbl.pack(fill="both", expand=True)
            cap = ttk.Label(where, style="Muted.TLabel", text="", anchor="center", wraplength=w)
            cap.pack(fill="x", pady=(4, 0))
            view = (img_lbl, cap, (w, h), {})
            views.append(view)
            img_lbl.bind("<Destroy>", lambda _e, v=view: v in views and views.remove(v), add="+")
            paint(view)
            return holder

        add_view(box)
        box._add_view = add_view

        def set_image(png: Optional[bytes], caption: str, blank: Optional[str] = None):
            state["png"] = png
            state["text"] = blank or blank_text
            state["caption"] = caption
            for v in list(views):
                try:
                    paint(v)
                except tk.TclError:
                    pass
        box._set_image = set_image
        return box, set_image

    repo_preview, set_repo_preview = preview_panel(tab_repo, "Select a repo to see its dash preview")
    repo_preview.grid(row=0, column=7, rowspan=2, sticky="n", padx=(10, 0))

    def on_repo_select(_e=None):
        sel = selected_repos()
        if len(sel) != 1:
            set_repo_preview(None, "", None if not sel else f"{len(sel)} repos selected")
            return
        r = sel[0]
        png = r.preview_png()
        if png:
            set_repo_preview(png, f"{r.dash or r.label}  ·  {r.cached_sha()[:7] if r.cached_sha() else ''}")
        else:
            enc_only = bool(r.cached_sha()) and r.dash and not png and r.is_enc_only()
            set_repo_preview(None, r.label, "No preview yet — press 'Refresh repos' to fetch this dash." if not r.cached_sha()
                             else "Encrypted add-on (.enc) — its picture is inside the encrypted file. Add an "
                                  "optional <Name>.png to the repo root to show a preview here." if enc_only
                             else "This dash has no .qml.png preview.")
    repo_tree.bind("<<TreeviewSelect>>", on_repo_select, add="+")

    rrow = ttk.Frame(tab_repo)
    rrow.grid(row=2, column=0, columnspan=7, sticky="ew", pady=(8, 0))
    add_btn = ttk.Button(rrow, text="Add repo…")
    add_btn.pack(side="left")
    rm_btn = ttk.Button(rrow, text="Remove")
    rm_btn.pack(side="left", padx=(6, 0))
    token_btn = ttk.Button(rrow, text="GitHub token…")
    token_btn.pack(side="right")
    check_btn = ttk.Button(rrow, text="Refresh repos", style="Accent.TButton")
    check_btn.pack(side="left", padx=(18, 0))
    install_sel_btn = ttk.Button(rrow, text="Install / update selected")
    install_sel_btn.pack(side="left", padx=(6, 0))
    install_all_btn = ttk.Button(rrow, text="Install all updates")
    install_all_btn.pack(side="left", padx=(6, 0))
    _dr = next((p for p in default_repos_paths() if p.is_file()), None)
    repo_hint = ttk.Label(tab_repo, style="Muted.TLabel", wraplength=900, justify="left",
                          text="Step 1 (on internet): 'Refresh repos' asks GitHub for each repo's latest commit "
                               "and stores the dash in a local cache.   Step 2 (on GARW Wi-Fi, no internet): "
                               "'Install / update selected' pushes the cached dashes to the unit. "
                               "A repo holds one dash (<Name>.qml + <Name>.qml.png at the repo root), dash folders, "
                               "and/or any number of encrypted add-ons (<Name>.enc at the root or in a folder, installed as-is).\n"
                               + (f"Default repos are read from {_dr} — edit that file to change the bundled list."
                                  if _dr else f"Put a {DEFAULT_REPOS_FILE} next to the app (one GitHub URL per line) to bundle default repos."))
    repo_hint.grid(row=3, column=0, columnspan=7, sticky="w", pady=(6, 0))
    lock_hint = ttk.Label(tab_repo, style="Warn.TLabel", wraplength=900, justify="left", text="")
    lock_hint.grid(row=4, column=0, columnspan=7, sticky="w", pady=(4, 0))
    tab_repo.rowconfigure(0, weight=1)
    tab_repo.columnconfigure(5, weight=1)

    def fill_repo_tree():
        sel = {repo_tree.item(i, "values")[0] for i in repo_tree.selection()}
        repo_tree.delete(*repo_tree.get_children())
        for r in repos:
            latest = f"{r.latest_sha[:7]}  {_fmt_date(r.latest_date)}  {r.latest_message or ''}" if r.latest_sha else "—"
            status = repo_status(r, installed)
            if not mon.get("unit") and installed and installed_seen["when"] and not status.startswith(("Error", "Not a v5", "Not checked")):
                status += f"  (device as of {_fmt_date(installed_seen['when'])})"
            csha = r.cached_sha()
            cached = ("✓ " + csha[:7]) if csha and csha == r.latest_sha else (csha[:7] + " (old)" if csha else "—")
            alln = r.all_names()
            shown = (f"{len(r.wanted_names())} of {len(alln)}: " + (", ".join(r.wanted_names()) or "none")
                     if r.selection is not None and len(alln) > 1 else (r.dash or "—"))
            iid = repo_tree.insert("", "end", values=(r.label, r.branch or "(default)", shown, latest, cached, status))
            if r.label in sel:
                repo_tree.selection_add(iid)
            tag = ("update" if status.startswith("Update") else
                   "ok" if status.startswith("Up to date") else "err" if status.startswith(("Error", "Not a v5")) else "")
            if tag:
                repo_tree.item(iid, tags=(tag,))
        try:
            on_repo_select()
        except NameError:
            pass
        repo_tree.tag_configure("update", foreground=P["warn"])
        repo_tree.tag_configure("ok", foreground=P["ok"])
        repo_tree.tag_configure("err", foreground=P["err"])
        autosize(repo_tree, max_w=520)

    def selected_repos() -> List[RepoEntry]:
        labels = {repo_tree.item(i, "values")[0] for i in repo_tree.selection()}
        return [r for r in repos if r.label in labels]

    def add_repo():
        url = ask_string(root, tk, ttk, "Add GitHub repo",
                         "Repository URL (e.g. https://github.com/owner/GTDash):")
        if not url:
            return
        try:
            entry = RepoEntry.from_url(url)
        except GitHubError as e:
            messagebox.showerror(APP_NAME, str(e), parent=root)
            return
        if any(r.label == entry.label for r in repos):
            messagebox.showinfo(APP_NAME, f"{entry.label} is already in the list.", parent=root)
            return

        def worker():
            """Only keep the repo if it really holds a v5 dash: look it up, download it and
            run the same validation an install would. Offline, add it unchecked."""
            token = cfg.get("github_token", "")
            online = known_online()
            ui(set_net, online)
            if not online:
                try:
                    cached = entry.validate_cache()
                except ValidationError as e:
                    msg = str(e)
                    log(f"  {entry.label} rejected (from cache): {msg.splitlines()[0]}")
                    ui(lambda: messagebox.showerror("Repo not added", f"{entry.label} was not added.\n\n{msg}", parent=root))
                    return
                repos.append(entry)
                ui(persist)
                ui(fill_repo_tree)
                log(f"No internet — {entry.label} added unchecked; it will be validated on the next 'Refresh repos'.")
                ui(lambda: messagebox.showwarning(
                    APP_NAME, f"{entry.label} was added but could NOT be validated — there is no internet.\n\n"
                    "It will be checked (and refused if it isn't a v5 dash) the next time you press "
                    "'Refresh repos' while online.", parent=root))
                return
            log(f"Checking {entry.label} …")
            try:
                c = entry.check(token)
                log(f"  {entry.label} [{entry.branch}]  {c['short']}  {_fmt_date(c['date'])}  {c['message']}")
                entry.download(token, log)          # validates the layout; raises ValidationError if not a dash
            except (GitHubError, ValidationError) as e:
                msg = str(e)
                log(f"  {entry.label} rejected: {msg.splitlines()[0]}")
                ui(lambda: messagebox.showerror(
                    "Repo not added",
                    f"{entry.label} was not added.\n\n{msg}\n\n"
                    "A v5 dash repo needs <Name>.qml and <Name>.qml.png at its root "
                    "(or one folder per dash laid out that way).", parent=root))
                return
            repos.append(entry)
            ui(persist)
            ui(fill_repo_tree)
            log(f"Added {entry.label} — dash '{entry.dash}' downloaded and ready.")
        start(worker)

    def set_token():
        cur = cfg.get("github_token", "")
        shown = (cur[:4] + "…" + cur[-4:]) if len(cur) > 8 else ("(set)" if cur else "(none)")
        val = ask_string(root, tk, ttk, "GitHub personal access token",
                         "Paste a GitHub token to raise the API limit from 60 to 5,000 requests/hour.\n"
                         "Public repos need no scopes — create a fine-grained token with no permissions at\n"
                         "github.com → Settings → Developer settings → Personal access tokens.\n"
                         f"Current: {shown}.  Leave empty and press OK to remove it.",
                         initial=cur)
        if val is None and cur:
            if messagebox.askyesno(APP_NAME, "Remove the stored GitHub token?", parent=root):
                cfg["github_token"] = ""
                persist()
                log("GitHub token removed.")
            return
        if val is None:
            return
        cfg["github_token"] = val.strip()
        persist()
        log("GitHub token saved (stored in config.json).")

    def remove_repos():
        sel = selected_repos()
        if not sel:
            return
        if messagebox.askyesno(APP_NAME, "Remove from the list (the dash stays on the device):\n\n  "
                               + "\n  ".join(r.label for r in sel), parent=root):
            for r in sel:
                repos.remove(r)
                if r.default:   # don't let default_repos.txt re-add it next launch
                    cfg.setdefault("removed_defaults", [])
                    if r.url not in cfg["removed_defaults"]:
                        cfg["removed_defaults"].append(r.url)
            persist()
            fill_repo_tree()

    def check_repos(targets: Optional[List[RepoEntry]] = None, auto: bool = False):
        targets = targets or list(repos)
        if not targets:
            log("No repos to check — use 'Add repo…' first.")
            return
        if not auto:
            mon["pending_net"] = False   # a manual check supersedes any queued automatic one

        def worker():
            log("Checking internet connection …")
            online = known_online()
            ui(set_net, online)
            if not online:
                cached = [r for r in targets if r.cached_sha()]
                log(f"No internet — cannot reach GitHub. {len(cached)}/{len(targets)} repo(s) have a cached "
                    "download and can still be installed from the cache.")
                where = mon.get("ssid")
                ui(lambda: show_tip(check_btn.winfo_rootx(), check_btn.winfo_rooty() - 44,
                                    f"Needs internet — you're on '{where or 'GARW'}' which has none. "
                                    f"{len(cached)}/{len(targets)} repo(s) are cached and can still be installed."))
                if unit_reachable(timeout=1.5):
                    with IC7Device(log, confirm) as dev:
                        dev.check_version()
                        refresh_installed(dev)
                return
            log(f"Checking {len(targets)} repo(s) on GitHub ...")
            token = cfg.get("github_token", "")
            for r in targets:
                try:
                    c = r.check(token)
                    log(f"  {r.label} [{r.branch}]  {c['short']}  {_fmt_date(c['date'])}  {c['message']}"
                        + ("   (unchanged — free re-check)" if c.get("unchanged") else ""))
                    if not r.is_downloaded():
                        r.download(token, log)
                    else:
                        r.validate_cache()
                except ValidationError as e:
                    r.error = "Not a v5 dash repo: " + str(e).splitlines()[0]
                    log(f"  {r.label}: {r.error}")
                except GitHubError as e:
                    r.error = str(e).splitlines()[0]
                    log(f"  {r.label}: {r.error}")
                ui(fill_repo_tree)
            ui(persist)
            ready = sum(1 for r in targets if r.is_downloaded())
            log(f"{ready}/{len(targets)} repo(s) downloaded and ready to install on the unit.")
            if RATE["remaining"] is not None:
                when = datetime.fromtimestamp(RATE["reset"]).strftime("%H:%M") if RATE["reset"] else "?"
                log(f"GitHub API budget: {RATE['remaining']}/{RATE['limit']} requests left this hour (resets {when}).")
            if not installed:
                if unit_reachable(timeout=1.5):
                    log("Reading installed dashes from the device ...")
                    with IC7Device(log, confirm) as dev:
                        dev.check_version()
                        refresh_installed(dev)
                else:
                    log("Device not reachable — showing GitHub status only. "
                        "Connect to GARW and press 'Check for updates' again to compare.")
            for r in targets:
                log(f"  {r.label}: {repo_status(r, installed)}")
        start(worker)

    def choose_items_dialog(r: RepoEntry, pkgs: List[DashPackage], on_done, action: str = "Install"):
        """Checklist of a library repo's dashes / add-ons. on_done(names) — or on_done(None) if cancelled."""
        win = tk.Toplevel(root)
        win.title(f"Choose designs — {r.label}")
        win.configure(bg=P["panel"])
        win.transient(root)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, wraplength=520, justify="left",
                  text=f"{r.label} holds {len(pkgs)} designs. Tick the ones to put on this unit — updates will only "
                       "touch these. Unticking one doesn't remove it from the unit (Device Dashes → Delete does).").pack(anchor="w")
        if r.selection is not None:
            pre = set(r.selection)
        else:
            pre = {p.name for p in pkgs if p.name in installed} or {p.name for p in pkgs}
        box = ttk.Frame(frm)
        box.pack(fill="both", expand=True, pady=(10, 6))
        cv = tk.Canvas(box, bg=P["panel"], highlightthickness=0, bd=0, height=min(360, 28 * len(pkgs) + 8), width=520)
        sb = ttk.Scrollbar(box, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side="left", fill="both", expand=True)
        if 28 * len(pkgs) + 8 > 360:
            sb.pack(side="right", fill="y")
        inner = ttk.Frame(cv)
        cv.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.bind("<MouseWheel>", lambda e: cv.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        vars_ = []
        for p in sorted(pkgs, key=lambda x: x.name.lower()):
            v = tk.BooleanVar(value=p.name in pre)
            on_unit = "on the unit" if p.name in installed else "not on the unit"
            kind = "encrypted add-on" if p.enc else "dash"
            ttk.Checkbutton(inner, variable=v, text=f"{p.name}   ·   {kind}   ·   {on_unit}").pack(anchor="w", pady=2)
            vars_.append((p.name, v))
        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(8, 0))
        go = ttk.Button(row, style="Accent.TButton")
        done = {"v": False}

        def count(*_):
            n = sum(v.get() for _, v in vars_)
            go.configure(text=f"{action} {n}" if action == "Install" else action, state="normal" if (n or action != "Install") else "disabled")

        def finish(val):
            if done["v"]:
                return
            done["v"] = True
            win.destroy()
            on_done(val)
        for _, v in vars_:
            v.trace_add("write", count)
        ttk.Button(row, text="All", width=6, command=lambda: [v.set(True) for _, v in vars_]).pack(side="left")
        ttk.Button(row, text="None", width=6, command=lambda: [v.set(False) for _, v in vars_]).pack(side="left", padx=(6, 0))
        go.configure(command=lambda: finish([n for n, v in vars_ if v.get()]))
        go.pack(side="right")
        ttk.Button(row, text="Cancel", command=lambda: finish(None)).pack(side="right", padx=(0, 8))
        win.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        win.bind("<Escape>", lambda e: finish(None))
        count()
        win.update_idletasks()
        x = root.winfo_rootx() + max(0, (root.winfo_width() - win.winfo_reqwidth()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - win.winfo_reqheight()) // 3)
        win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()

    def ask_items(r: RepoEntry, pkgs: List[DashPackage]) -> Optional[List[str]]:
        """From a worker thread: show the checklist on the Tk thread and wait for the answer."""
        result, ev = {}, threading.Event()

        def done(val):
            result["v"] = val
            ev.set()
        root.after(0, lambda: choose_items_dialog(r, pkgs, done))
        ev.wait()
        return result.get("v")

    def choose_designs(r: RepoEntry):
        """Right-click → Choose designs…: change what this unit takes from a library repo, without installing."""
        c = r.cached()
        if not c:
            messagebox.showinfo(APP_NAME, "Press 'Refresh repos' while online first, so the repo's contents are known.", parent=root)
            return
        try:
            pkgs = packages_from_github_zip(c[1].read_bytes(), {"url": r.url})
        except ValidationError as e:
            messagebox.showerror(APP_NAME, str(e), parent=root)
            return

        def done(val):
            if val is None:
                return
            r.selection = val
            log(f"{r.label}: installing {len(val)} of {len(pkgs)} — " + (", ".join(val) or "none"))
            persist()
            fill_repo_tree()
        choose_items_dialog(r, pkgs, done, action="Save")

    def install_repos(targets: List[RepoEntry], ask: bool = True):
        """ask: show the checklist for every library repo (manual install). Otherwise only for a library repo
        that has no saved choice yet (Install all updates)."""
        if not targets:
            return

        def worker():
            token = cfg.get("github_token", "")
            names = ", ".join(r.label for r in targets)
            log("=" * 60)
            log(f"Preparing install of {names} …")
            offline = not known_online()
            ui(set_net, not offline)
            log("No internet — installing from the local cache." if offline else "Internet available.")
            pkgs: List[DashPackage] = []
            for r in targets:
                rp = r.fetch_packages(token, log, offline=offline)
                if len(rp) > 1:
                    if ask or r.selection is None:
                        chosen = ask_items(r, rp)
                        if chosen is None:
                            log(f"  {r.label}: skipped (checklist cancelled)")
                            continue
                        r.selection = chosen
                    rp = [p for p in rp if p.name in r.selection]
                    log(f"  {r.label}: {len(rp)} chosen — " + (", ".join(p.label for p in rp) or "none"))
                pkgs.extend(rp)
            for n in (n for p in pkgs for n in p.notes):
                log(f"  note: {n}")
            ui(persist)
            ui(fill_repo_tree)
            if not pkgs:
                log("Nothing to install.")
                return
            install_packages(pkgs, "GitHub")
        start(worker)

    def install_selected():
        sel = selected_repos()
        if not sel:
            messagebox.showinfo(APP_NAME, "Select one or more repos first.", parent=root)
            return
        install_repos(sel)

    def install_all_updates():
        # only dashes already on the unit that have a newer version: a dash that isn't installed is
        # installed on purpose (select it → Install selected), never as an "update"
        todo = [r for r in repos if r.cached_sha() and not r.error
                and repo_status(r, installed).startswith("Update ")]
        if not todo:
            log("Nothing to update — every installed dash is already up to date on the unit "
                "(run 'Refresh repos' while online first). Dashes that aren't installed yet: select them → Install selected.")
            return
        install_repos(todo, ask=False)

    add_btn.configure(command=add_repo)
    rm_btn.configure(command=remove_repos)
    token_btn.configure(command=set_token)
    check_btn.configure(command=lambda: check_repos())
    install_sel_btn.configure(command=install_selected)
    install_all_btn.configure(command=install_all_updates)
    repo_tree.bind("<Double-1>", lambda e: install_selected())

    # right-click menu on a repo row
    repo_menu = tk.Menu(root, tearoff=0, bg=P["field"], fg=P["text"], activebackground=P["accent"],
                        activeforeground="#111318", relief="flat", bd=0)

    def copy_text(text: str, what: str):
        root.clipboard_clear()
        root.clipboard_append(text)
        log(f"Copied {what}: {text}")

    def open_in_browser(url: str):
        import webbrowser
        webbrowser.open(url)

    def repo_context(e):
        iid = repo_tree.identify_row(e.y)
        if not iid:
            return
        if iid not in repo_tree.selection():
            repo_tree.selection_set(iid)
        repo_tree.focus(iid)
        sel = selected_repos()
        if not sel:
            return
        r = sel[0]
        repo_menu.delete(0, "end")
        one = len(sel) == 1
        repo_menu.add_command(label=f"Copy repo URL{'s' if not one else ''}",
                              command=lambda: copy_text("\n".join(x.url for x in sel), "repo URL" if one else f"{len(sel)} repo URLs"))
        if one:
            repo_menu.add_command(label="Copy commit SHA" if r.latest_sha else "Copy commit SHA (not checked yet)",
                                  state="normal" if r.latest_sha else "disabled",
                                  command=lambda: copy_text(r.latest_sha, "commit SHA"))
            repo_menu.add_command(label="Open on GitHub", command=lambda: open_in_browser(r.url))
            if len(r.all_names()) > 1:
                repo_menu.add_command(label="Choose designs…", command=lambda: choose_designs(r))
        repo_menu.add_separator()
        repo_menu.add_command(label="Install / update selected", command=install_selected,
                              state="normal" if mon.get("unit") else "disabled")
        repo_menu.add_command(label="Refresh this repo" if one else "Refresh selected repos",
                              command=lambda: check_repos(sel))
        repo_menu.add_separator()
        repo_menu.add_command(label="Remove from list…", command=remove_repos)
        try:
            repo_menu.tk_popup(e.x_root, e.y_root)
        finally:
            repo_menu.grab_release()
    repo_tree.bind("<Button-3>", repo_context)          # Windows / Linux
    repo_tree.bind("<Button-2>", repo_context)          # macOS Tk reports right-click as button 2
    if sys.platform == "darwin":
        # macOS: ctrl-click is a right-click. Elsewhere Ctrl+click must stay the Treeview's own
        # "add to the selection" (it used to open this menu on Linux / Windows too).
        repo_tree.bind("<Control-Button-1>", repo_context)

    finish_page(page_repo, tab_repo, collapse=(repo_preview,))
    tab_repo = page_repo
    # ---------- Tab 3: Device ----------
    page_dev, tab_dev = tab_dev, scroll_page(tab_dev)
    dcols = ("name", "active", "valid", "files", "source", "commit", "installed")
    dev_tree = ttk.Treeview(tab_dev, columns=dcols, show="headings", selectmode="extended", height=8)
    for c, txt, w in (("name", "Dash", 150), ("active", "Active", 70), ("valid", "Valid", 90), ("files", "Files", 55),
                      ("source", "Source", 220), ("commit", "Commit", 80), ("installed", "Installed", 130)):
        dev_tree.heading(c, text=txt)
        dev_tree.column(c, width=w, anchor="center", stretch=False)
    dev_tree.grid(row=0, column=0, columnspan=6, sticky="nsew")
    dev_sb = ttk.Scrollbar(tab_dev, command=dev_tree.yview)
    dev_sb.grid(row=0, column=6, sticky="ns")
    dev_hsb = ttk.Scrollbar(tab_dev, orient="horizontal", command=dev_tree.xview)
    dev_hsb.grid(row=1, column=0, columnspan=6, sticky="ew")
    dev_tree.configure(yscrollcommand=dev_sb.set, xscrollcommand=dev_hsb.set)

    drow = ttk.Frame(tab_dev)
    drow.grid(row=2, column=0, columnspan=7, sticky="ew", pady=(8, 0))
    refresh_btn = ttk.Button(drow, text="Refresh")
    refresh_btn.pack(side="left")
    install_zip_btn = ttk.Button(drow, text="Install from .zip/.enc…", style="Accent.TButton")
    install_zip_btn.pack(side="left", padx=(18, 0))
    dl_sel_btn = ttk.Button(drow, text="Download selected…")
    dl_sel_btn.pack(side="left", padx=(18, 0))
    dl_all_btn = ttk.Button(drow, text="Backup all…")
    dl_all_btn.pack(side="left", padx=(6, 0))
    delete_btn = ttk.Button(drow, text="Delete selected…", style="Danger.TButton")
    delete_btn.pack(side="left", padx=(18, 0))
    active_btn = ttk.Button(drow, text="Active screens…")
    active_btn.pack(side="left", padx=(18, 0))
    drow2 = ttk.Frame(tab_dev)
    drow2.grid(row=3, column=0, columnspan=7, sticky="ew", pady=(6, 0))
    dev_status = ttk.Label(drow2, style="Muted.TLabel", text="Press Refresh to read the library from the unit.")
    dev_status.pack(side="left")
    active_lbl = ttk.Label(tab_dev, style="Muted.TLabel", text="Active screens: (not read)", wraplength=860, justify="left")
    active_lbl.grid(row=4, column=0, columnspan=7, sticky="w", pady=(2, 0))
    restart_btn = ttk.Button(drow2, text="Restart GARW Binary")
    restart_btn.pack(side="right")
    tab_dev.rowconfigure(0, weight=1)
    tab_dev.columnconfigure(5, weight=1)
    dev_preview, set_dev_preview = preview_panel(tab_dev, "Select a dash to see its preview")
    dev_preview.grid(row=0, column=7, rowspan=2, sticky="n", padx=(10, 0))
    dev_png_cache: Dict[str, Optional[bytes]] = {}   # name -> png, cleared on every device refresh

    def on_dev_select(_e=None):
        names = [dev_tree.item(i, "values")[0] for i in dev_tree.selection()]
        if len(names) != 1:
            set_dev_preview(None, "", None if not names else f"{len(names)} dashes selected")
            return
        name = names[0]
        if any(r["name"] == name and r.get("enc") for r in device_rows):
            set_dev_preview(None, name, "Encrypted GARW add-on — no preview available.")
            return
        if name in dev_png_cache:
            set_dev_preview(dev_png_cache[name], name, "This dash has no .qml.png preview.")
            return
        set_dev_preview(None, name, "Loading preview from the device …")

        def worker():
            try:
                with IC7Device(log, confirm) as dev:
                    png = dev.read_dash_png(name)
            except Exception as e:
                log(f"Preview for {name}: {e}")
                png = None
            dev_png_cache[name] = png
            sel = [dev_tree.item(i, "values")[0] for i in dev_tree.selection()]
            if sel == [name]:
                ui(set_dev_preview, png, name, "This dash has no .qml.png preview.")
        threading.Thread(target=worker, daemon=True).start()
    dev_tree.bind("<<TreeviewSelect>>", on_dev_select, add="+")

    # from screen_enabled.txt at the last device refresh; "indices" holds ints (index format, older binaries)
    # or library names (name format, newer binaries) — "format" says which
    active_state = {"indices": [], "lines": 0, "format": SCREEN_FORMAT_INDEX}

    def by_name() -> bool:
        return active_state.get("format") == SCREEN_FORMAT_NAME

    def library_name(n: str) -> Optional[str]:
        """The library entry a name-format line refers to (exact first, then ignoring case)."""
        names = [r["name"] for r in device_rows]
        return n if n in names else next((x for x in names if x.lower() == n.lower()), None)

    def screen_table():
        return screen_index_table(device_rows)

    def active_slots_for(name: str) -> str:
        """'1' / '1, 4' — which active slot(s) show this dash."""
        if by_name():
            slots = [str(k + 1) for k, v in enumerate(active_state["indices"]) if library_name(v) == name]
            return f"● {', '.join(slots)}" if slots else ""
        idx = next((i for i, n, b in screen_table() if n == name and not b), None)
        if idx is None:
            return ""
        slots = [str(k + 1) for k, v in enumerate(active_state["indices"]) if v == idx]
        return (f"● {', '.join(slots)}  (#{idx})") if slots else f"#{idx}"

    def fill_device_tree():
        dev_tree.delete(*dev_tree.get_children())
        for r in device_rows:
            s = r["source"] or {}
            if r.get("enc"):
                valid = "✓ encrypted"
                src = (f"{s.get('owner')}/{s.get('repo')} [{s.get('branch')}]  (.enc)" if s.get("repo")
                       else "GARW add-on (.enc)")
            else:
                valid = "✓" if (r["has_qml"] and r["has_png"]) else "✗ " + (
                    "no .qml" if not r["has_qml"] else "no .png")
                src = f"{s.get('owner')}/{s.get('repo')} [{s.get('branch')}]" if s.get("repo") else (
                    "manual upload" if not s else "?")
            act = active_slots_for(r["name"])
            iid = dev_tree.insert("", "end", values=(
                r["name"], act, valid, r["files"], src, (s.get("sha") or "")[:7], _fmt_date(s.get("installed"))))
            if not r.get("enc") and not (r["has_qml"] and r["has_png"]):
                dev_tree.item(iid, tags=("bad",))
            elif act:
                dev_tree.item(iid, tags=("active",))
        dev_tree.tag_configure("bad", foreground=P["err"])
        dev_tree.tag_configure("active", foreground=P["ok"])
        table = {i: (n, b) for i, n, b in screen_table()}
        if active_state["indices"] and by_name():
            desc = "  ·  ".join(f"{k + 1}: {v}" + ("" if library_name(v) else " (not in library)")
                               for k, v in enumerate(active_state["indices"]))
            active_lbl.configure(text=f"Active screens ({len(active_state['indices'])}, by name):  {desc}")
        elif active_state["indices"]:
            desc = "  ·  ".join(f"{k + 1}: {table[v][0] + (' (built-in)' if table[v][1] else '')}" if v in table else f"{k + 1}: index {v} (?)"
                               for k, v in enumerate(active_state["indices"]))
            active_lbl.configure(text=f"Active screens ({len(active_state['indices'])}):  {desc}")
        else:
            active_lbl.configure(text="Active screens: (not read)")
        autosize(dev_tree)
        dev_status.configure(text=f"{len(device_rows)} dash(es) in {LIBRARY_DIR}   ·   "
                                  f"read {datetime.now().strftime('%H:%M:%S')}")

    def do_refresh():
        def worker():
            if not gui_preflight():
                return
            with IC7Device(log, confirm) as dev:
                dev.check_version()
                rows = refresh_installed(dev)
            log(f"{len(rows)} dash(es) on device: " + (", ".join(r['name'] for r in rows) or "(none)"))
        start(worker)

    def do_active_screens():
        """Pick which screen fills each active slot. The slot count is what the device has now
        (at most MAX_ACTIVE_SCREENS); a slot can be left empty to run fewer screens."""
        if not device_rows:
            messagebox.showinfo(APP_NAME, "Refresh the device list first.", parent=root)
            return
        table = screen_table()
        if by_name():
            # newer binaries: the file lists library names (folders, and .enc add-ons without the extension)
            enc = {r["name"] for r in device_rows if r.get("enc")}
            lib = library_order(device_rows)
            labels = [n + ("  (encrypted add-on)" if n in enc else "") for n in lib]
            by_label = dict(zip(labels, lib))
            # names in the file that aren't in the library still show, so applying doesn't silently drop them
            for v in active_state["indices"]:
                if library_name(v) is None:
                    lab = f"{v}  (not in library)"
                    labels.append(lab)
                    by_label[lab] = v
            current = [library_name(v) or v for v in active_state["indices"]] or ([lib[0]] if lib else [])
        else:
            labels = [f"{i}  ·  {n}" + ("  (built-in)" if b else "") for i, n, b in table]
            by_label = {lab: i for lab, (i, _, _) in zip(labels, table)}
            current = list(active_state["indices"]) or [table[0][0]]
        n_slots = min(max(len(current), 1), MAX_ACTIVE_SCREENS)
        win = tk.Toplevel(root)
        win.title("Active screens")
        win.configure(bg=P["panel"])
        win.transient(root)
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, wraplength=520, justify="left",
                  text=f"The device shows {n_slots} screen{'s' if n_slots != 1 else ''} (the number it has now — that's the "
                       f"maximum). Pick what goes in each slot; '(empty)' drops a slot. Left/Right on the "
                       "cluster steps through the slots in this order.").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        vars_: List[tk.StringVar] = []
        for k in range(n_slots):
            ttk.Label(frm, text=f"Slot {k + 1}:").grid(row=k + 1, column=0, sticky="e", padx=(0, 8), pady=2)
            v = tk.StringVar()
            cur = current[k] if k < len(current) else None
            v.set(next((lab for lab, i in by_label.items() if i == cur), "(empty)"))
            cb = ttk.Combobox(frm, textvariable=v, values=labels + ["(empty)"], state="readonly", width=40)
            cb.grid(row=k + 1, column=1, sticky="w", pady=2)
            vars_.append(v)
        note = ttk.Label(frm, style="Muted.TLabel", wraplength=520, justify="left",
                         text=f"Writes {SCREEN_ENABLED_FILE} "
                              + ("by screen name (this unit's firmware lists screens by name)" if by_name()
                                 else "by screen index") +
                              ", then the GARW binary restarts so it reloads the list.")
        note.grid(row=n_slots + 1, column=0, columnspan=2, sticky="w", pady=(10, 0))
        row = ttk.Frame(frm)
        row.grid(row=n_slots + 2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        result = {"v": None}

        def ok(_e=None):
            chosen = [by_label[v.get()] for v in vars_ if v.get() in by_label]
            if not chosen:
                messagebox.showerror(APP_NAME, "At least one slot needs a screen.", parent=win)
                return
            result["v"] = chosen
            win.destroy()

        def cancel(_e=None):
            win.destroy()
        ttk.Button(row, text="Cancel", command=cancel).pack(side="right")
        ttk.Button(row, text="Apply to device", style="Accent.TButton", command=ok).pack(side="right", padx=(0, 8))
        win.bind("<Escape>", cancel)
        win.grab_set()
        root.wait_window(win)
        chosen = result["v"]
        if chosen is None or chosen == current:
            return
        names = {i: n for i, n, _ in table}
        fmt = active_state.get("format", SCREEN_FORMAT_INDEX)

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log("ACTIVE SCREENS" + (" (by name)" if fmt == SCREEN_FORMAT_NAME else "") + ": "
                + "  ·  ".join(f"{k + 1}: {i if fmt == SCREEN_FORMAT_NAME else names.get(i, i)}" for k, i in enumerate(chosen)))
            with IC7Device(log, confirm) as dev:
                dev.check_version()
                dev.write_enabled_screens(chosen, active_state["lines"], fmt)
                refresh_installed(dev)
                log("Restarting the GARW binary so it reloads the screen list …")
                try:
                    dev.restart_dash_app()
                except Exception as e:
                    log(f"WARNING: could not restart the GARW binary ({e}) — reboot the device to apply.")
            log("Done.")
        start(worker)

    def do_download_dashes(all_dashes: bool):
        names = ([r["name"] for r in device_rows] if all_dashes
                 else [dev_tree.item(i, "values")[0] for i in dev_tree.selection()])
        enc_names = {r["name"] for r in device_rows if r.get("enc")}
        skipped = [n for n in names if n in enc_names]
        names = [n for n in names if n not in enc_names]
        if skipped:
            log("Encrypted add-on(s) can't be backed up as dash zips, skipped: " + ", ".join(skipped))
        if not names:
            if skipped:
                messagebox.showinfo(APP_NAME, "Encrypted GARW add-ons (" + ", ".join(skipped) + ") can't be downloaded as a dash zip.", parent=root)
                return
            messagebox.showinfo(APP_NAME, "Nothing to download — refresh first" + ("" if all_dashes else ", then select dashes") + ".", parent=root)
            return
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        default = f"GARW_dashes_{stamp}.zip" if all_dashes or len(names) > 1 else f"{names[0]}.zip"
        dest = filedialog.asksaveasfilename(title="Save dash backup as…", initialfile=default, defaultextension=".zip",
                                            filetypes=[("Zip archive", "*.zip")], parent=root)
        if not dest:
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log(f"DOWNLOAD {len(names)} dash(es) → {dest}")
            with IC7Device(log, confirm, set_progress) as dev:
                dev.check_version()
                n_dash, n_files = dev.download_dashes_zip(names, dest)
            # prove the result is something 'Install from .zip' will accept
            try:
                pkgs = validate_zip(dest)
                verdict = f"Verified: {len(pkgs)} dash(es) ready to put back with 'Install from .zip/.enc…'."
            except ValidationError as e:
                verdict = f"WARNING: the zip was saved but the install check reports: {str(e).splitlines()[0]}"
            log(f"Saved {n_dash} dash(es), {n_files} file(s) → {dest}")
            log(verdict)
            ui(lambda: messagebox.showinfo(APP_NAME, f"Saved {n_dash} dash(es) ({n_files} files) to\n{dest}\n\n{verdict}", parent=root))
        start(worker)

    def do_delete():
        names = [dev_tree.item(i, "values")[0] for i in dev_tree.selection()]
        if not names:
            messagebox.showinfo(APP_NAME, "Select one or more dashes to delete.", parent=root)
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.check_version()
                removed = dev.delete_dashes(names)
                refresh_installed(dev)
                if removed:
                    apply_after(dev)
        start(worker)

    def do_reboot():
        if not messagebox.askyesno(APP_NAME, "Reboot the GARW device now?", parent=root):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.reboot()
        start(worker)

    def do_restart_app():
        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.restart_dash_app()
        start(worker)

    refresh_btn.configure(command=do_refresh)
    install_zip_btn.configure(command=do_install_zip)
    active_btn.configure(command=do_active_screens)
    dl_sel_btn.configure(command=lambda: do_download_dashes(False))
    dl_all_btn.configure(command=lambda: do_download_dashes(True))
    delete_btn.configure(command=do_delete)
    restart_btn.configure(command=do_restart_app)

    finish_page(page_dev, tab_dev, collapse=(dev_preview,))
    tab_dev = page_dev
    # ---------- Tab 4: Settings files (/opt/IC7/screen_configs) ----------
    page_cfg, tab_cfg = tab_cfg, scroll_page(tab_cfg)
    ttk.Label(tab_cfg, style="Muted.TLabel", wraplength=760, justify="left",
              text=f"Per-dash settings live in {SCREEN_CONFIGS_DIR} — each dash names its own file inside its "
                   ".qml. Download them to keep a backup or tweak by hand, then upload to restore.").grid(
        row=0, column=0, columnspan=7, sticky="w", pady=(0, 8))
    ccols = ("name", "dashes", "size", "mtime")
    cfg_tree = ttk.Treeview(tab_cfg, columns=ccols, show="headings", selectmode="extended", height=8)
    for c, txt, w in (("name", "Settings file", 200), ("dashes", "Used by dash", 160),
                      ("size", "Size", 70), ("mtime", "Modified on unit", 140)):
        cfg_tree.heading(c, text=txt)
        cfg_tree.column(c, width=w, anchor="center", stretch=False)
    cfg_tree.grid(row=1, column=0, columnspan=3, sticky="nsew")
    cfg_sb = ttk.Scrollbar(tab_cfg, command=cfg_tree.yview)
    cfg_sb.grid(row=1, column=3, sticky="ns")
    cfg_tree.configure(yscrollcommand=cfg_sb.set)

    edit_wrap = ttk.Frame(tab_cfg)
    edit_wrap.grid(row=1, column=4, columnspan=3, sticky="nsew", padx=(10, 0))
    gutter = tk.Text(edit_wrap, width=30, wrap="none", state="disabled", font=mono, takefocus=False,
                     bg=P["panel"], fg=P["muted"], relief="flat", bd=0, padx=8, pady=8, highlightthickness=0,
                     cursor="arrow", **_sp)
    gutter.pack(side="left", fill="y")
    gutter.tag_configure("idx", foreground=P["muted"])
    gutter.tag_configure("name", foreground=P["text"])
    gutter.tag_configure("cur", background=P["sel"])
    preview = tk.Text(edit_wrap, width=14, wrap="none", state="disabled", font=mono, undo=True,
                      bg=P["field"], fg=P["text"], insertbackground=P["accent"], relief="flat", bd=0,
                      padx=10, pady=8, highlightthickness=1, highlightbackground=P["line"],
                      highlightcolor=P["accent"], **_sp)
    preview.pack(side="left", fill="both", expand=True)
    preview.tag_configure("cur", background=P["sel"])
    edit_sb = ttk.Scrollbar(edit_wrap, command=lambda *a: (preview.yview(*a), gutter.yview(*a)))
    edit_sb.pack(side="right", fill="y")

    def _sync_scroll(*a):
        edit_sb.set(*a)
        if not gutter_message():               # a message in the left panel stays put
            gutter.yview_moveto(a[0])
    preview.configure(yscrollcommand=_sync_scroll)
    gutter.configure(yscrollcommand=lambda *a: preview.yview_moveto(a[0]))
    cfg_map: Dict[str, Dict[int, dict]] = {}        # dash name -> parsed line map (session cache)
    cfg_props: Dict[str, Dict[str, dict]] = {}      # dash name -> its declared QML properties (for JSON keys)
    detail_lbl = ttk.Label(tab_cfg, style="Muted.TLabel", wraplength=420, justify="left",
                           text="Select a file: each line is shown with the dash property it feeds "
                                "(or, for a .json file, the setting's key).")
    detail_lbl.grid(row=3, column=4, columnspan=3, sticky="w", padx=(10, 0), pady=(4, 0))
    prow = ttk.Frame(tab_cfg)
    prow.grid(row=2, column=4, columnspan=3, sticky="ew", padx=(10, 0), pady=(4, 0))
    preview_title = ttk.Label(prow, style="Muted.TLabel", text="Select a file to edit it")
    preview_title.pack(side="left")
    cfg_save_btn = ttk.Button(prow, text="Save to unit", style="Accent.TButton", state="disabled")
    cfg_save_btn.pack(side="right")
    cfg_revert_btn = ttk.Button(prow, text="Revert", state="disabled")
    cfg_revert_btn.pack(side="right", padx=(0, 6))
    edit_state = {"name": None, "orig": "", "dirty": False}

    crow = ttk.Frame(tab_cfg)
    crow.grid(row=4, column=0, columnspan=7, sticky="ew", pady=(10, 0))
    cfg_refresh_btn = ttk.Button(crow, text="Refresh")
    cfg_refresh_btn.pack(side="left")
    cfg_dl_btn = ttk.Button(crow, text="Download selected…")
    cfg_dl_btn.pack(side="left", padx=(6, 0))
    cfg_dl_all_btn = ttk.Button(crow, text="Download all…")
    cfg_dl_all_btn.pack(side="left", padx=(6, 0))
    cfg_backup_btn = ttk.Button(crow, text="Backup all to .zip…")
    cfg_backup_btn.pack(side="left", padx=(18, 0))
    cfg_restore_btn = ttk.Button(crow, text="Restore from .zip…")
    cfg_restore_btn.pack(side="left", padx=(6, 0))
    cfg_up_btn = ttk.Button(crow, text="Upload files…", style="Accent.TButton")
    cfg_up_btn.pack(side="left", padx=(18, 0))
    cfg_del_btn = ttk.Button(crow, text="Delete settings file…", style="Danger.TButton")
    cfg_del_btn.pack(side="left", padx=(18, 0))
    cfg_status = ttk.Label(tab_cfg, style="Muted.TLabel", text="Press Refresh to read settings files from the unit.")
    cfg_status.grid(row=5, column=0, columnspan=7, sticky="w", pady=(6, 0))
    tab_cfg.rowconfigure(1, weight=1)
    tab_cfg.columnconfigure(0, weight=2)
    tab_cfg.columnconfigure(4, weight=3)

    def fill_cfg_tree():
        cfg_tree.delete(*cfg_tree.get_children())
        for r in config_rows:
            missing = r["size"] is None
            iid = cfg_tree.insert("", "end", values=(
                r["name"], (", ".join(r["dashes"]) + ("  (encrypted)" if r.get("enc") else "")) or "—",
                "missing" if missing else f"{r['size']:,} B",
                "" if missing else datetime.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d %H:%M")))
            if missing:
                cfg_tree.item(iid, tags=("missing",))
        cfg_tree.tag_configure("missing", foreground=P["muted"])
        autosize(cfg_tree)
        present = sum(1 for r in config_rows if r["size"] is not None)
        cfg_status.configure(text=f"{present} settings file(s) in {SCREEN_CONFIGS_DIR}   ·   "
                                  f"read {datetime.now().strftime('%H:%M:%S')}")

    def update_edit_buttons():
        dirty = edit_state["dirty"] and edit_state["name"] and not state["busy"]
        cfg_save_btn.configure(state="normal" if dirty else "disabled")
        cfg_revert_btn.configure(state="normal" if dirty else "disabled")
        if edit_state["name"]:
            body = preview.get("1.0", "end-1c")
            if is_json_config(edit_state["name"]):
                bad = json_problem(body)
                count = "not valid JSON" if bad else f"{len(json_line_paths(body))} setting(s), JSON"
            else:
                count = f"{len(body.split(chr(10))) - (1 if body.endswith(chr(10)) else 0)} value(s)"
            preview_title.configure(
                text=f"{edit_state['name']}  ·  {count}" + ("  ·  edited" if edit_state["dirty"] else ""),
                style="Warn.TLabel" if edit_state["dirty"] else "Muted.TLabel")

    def gutter_message() -> Optional[Tuple[str, List[str]]]:
        """(title, paragraphs) when the left panel can't name the lines, else None."""
        if not edit_state.get("name"):
            return None
        if is_json_config(edit_state["name"]):
            return None                                  # a JSON file names its own settings: the keys
        if edit_state.get("enc"):
            return ("Encrypted dash",
                    ["Setting labels are encrypted with the dash. Use the UP arrow on your controller to enter the "
                     "dash settings and update the values there.",
                     "The values on the right can still be edited if you know the order."])
        if not current_map():
            return ("Setting labels unknown",
                    ["Use the UP arrow on your controller to enter the dash settings and update the values there.",
                     "The values on the right can still be edited if you know the order."])
        return None

    def current_map() -> Dict[int, dict]:
        dash = edit_state.get("dash")
        return cfg_map.get(dash, {}) if dash else {}

    def render_gutter():
        cmap = current_map()
        n = int(preview.index("end-1c").split(".")[0])
        gutter.configure(state="normal")
        gutter.delete("1.0", "end")
        json_file = bool(edit_state.get("name")) and is_json_config(edit_state["name"])
        # a JSON file names its own settings (the keys are in the text): no side panel repeating them
        if json_file and gutter.winfo_manager():
            gutter.pack_forget()
        elif not json_file and not gutter.winfo_manager():
            gutter.pack(side="left", fill="y", before=preview)
        if json_file:
            gutter.configure(state="disabled")
            highlight_current_line()
            return
        msg = gutter_message()
        if msg:
            # no line names to show: say why and what to do instead (the message stays put while values scroll)
            import textwrap
            title, body = msg
            gutter.insert("end", title + "\n\n", "name")
            for para in body:
                gutter.insert("end", "\n".join(textwrap.wrap(para, 26)) + "\n\n", "idx")
            gutter.configure(state="disabled")
            highlight_current_line()
            return
        for i in range(n):
            info = cmap.get(i)
            label = info["name"] if info else ("" if not cmap else "?")
            gutter.insert("end", f"{i:>2}  ", "idx")
            gutter.insert("end", f"{label[:24]}\n", "name")
        gutter.configure(state="disabled")
        highlight_current_line()

    def highlight_current_line(_e=None):
        if not edit_state["name"]:
            return
        line = int(preview.index("insert").split(".")[0])
        for w in ((preview,) if gutter_message() else (preview, gutter)):
            w.tag_remove("cur", "1.0", "end")
            w.tag_add("cur", f"{line}.0", f"{line}.0 lineend+1c")
        if is_json_config(edit_state["name"]):
            body = preview.get("1.0", "end-1c")
            bad = json_problem(body)
            if bad:
                detail_lbl.configure(text=f"Not valid JSON — {bad}. Fix it before saving.")
                return
            path = json_line_paths(body).get(line - 1)
            if not path:
                detail_lbl.configure(text=f"line {line}")
                return
            try:
                val = json_lookup(json.loads(body), path)
            except (KeyError, IndexError, TypeError, ValueError):
                val = None
            kind = {dict: "object", list: "list", bool: "true/false", str: "text", int: "number",
                    float: "number", type(None): "null"}.get(type(val), "")
            shown = (f"{len(val)} item(s)" if isinstance(val, (dict, list)) else json.dumps(val, ensure_ascii=False))
            leaf = re.sub(r"\[\d+\]$", "", path).rsplit(".", 1)[-1]
            prop = cfg_props.get(edit_state.get("dash") or "", {}).get(leaf)
            extra = (f"   ·   root.{leaf} ({prop['type']})" + (f", default {prop['default']}" if prop["default"] else "")
                     if prop else "")
            detail_lbl.configure(text=f"{path}  =  {shown}   ({kind}){extra}")
            return
        cmap = current_map()
        info = cmap.get(line - 1)
        value = preview.get(f"{line}.0", f"{line}.0 lineend").strip()
        if edit_state.get("enc"):
            detail_lbl.configure(text=f"line {line - 1}   ·   value: {value or '(empty)'}   "
                                      f"({edit_state.get('dash')} is an encrypted dash — its setting labels are encrypted with it)")
            return
        if info:
            typ = f" ({info['type']})" if info["type"] else ""
            dflt = f"   default {info['default']}" if info["default"] else ""
            detail_lbl.configure(text=f"line {line - 1}  →  root.{info['name']}{typ}{dflt}   ·   current value: {value or '(empty)'}")
        elif cmap:
            detail_lbl.configure(text=f"line {line - 1}: not read by {edit_state.get('dash')}.qml (reserved / unused)")
        else:
            detail_lbl.configure(text=f"line {line - 1}   ·   value: {value or '(empty)'}   (setting labels unknown)")

    def show_preview(name: str, text: str, dash: Optional[str] = None, enc: bool = False):
        if is_json_config(name) and text.strip().count("\n") == 0 and not json_problem(text):
            # written on one line (as code often saves it): spread it out, one setting per line, to edit.
            # It is only saved like this if you change something.
            obj = json.loads(text)
            if isinstance(obj, (dict, list)) and len(obj) > 1:
                text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
        preview.configure(state="normal")
        preview.delete("1.0", "end")
        preview.insert("end", text)
        preview.edit_reset()
        preview.edit_modified(False)
        edit_state.update(name=name, orig=text, dirty=False, dash=dash, enc=enc)
        render_gutter()
        preview.mark_set("insert", "1.0")
        highlight_current_line()
        update_edit_buttons()

    def on_preview_modified(_evt=None):
        if not preview.edit_modified():
            return
        preview.edit_modified(False)
        if edit_state["name"]:
            edit_state["dirty"] = preview.get("1.0", "end-1c") != edit_state["orig"]
            update_edit_buttons()
            render_gutter()

    def discard_edits_ok() -> bool:
        if not edit_state["dirty"]:
            return True
        return messagebox.askyesno(APP_NAME, f"Discard unsaved changes to {edit_state['name']}?", parent=root)

    def reload_dash_settings():
        """No reboot needed for settings: the dash re-reads its file when the screen changes.
        Flip to the next screen and back with the controller (Right, then Left)."""
        log("Reloading settings on the dash: Right, wait 2 s, Left …")
        time.sleep(0.5)          # let the file settle on the unit after the save
        ctl.tap("right")
        time.sleep(SETTINGS_FLIP_S)   # let the next screen come up fully
        ctl.tap("left")
        log("Dash returned to the screen with the new settings.")

    def do_cfg_save():
        name = edit_state["name"]
        if not name or not edit_state["dirty"]:
            return
        text = preview.get("1.0", "end-1c")
        if edit_state["orig"].endswith("\n") and not text.endswith("\n"):
            text += "\n"  # keep the file's trailing newline; the IC7 reads one value per line
        if is_json_config(name):
            bad = json_problem(text)
            if bad:
                messagebox.showerror(APP_NAME, f"{name} isn't valid JSON, so it wasn't saved — the dash couldn't "
                                               f"read it.\n\n{bad}", parent=root)
                return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm, set_progress) as dev:
                dev.check_version()
                dev.write_config(name, text)
                refresh_configs(dev)
            edit_state.update(orig=text, dirty=False)
            ui(update_edit_buttons)
            reload_dash_settings()
            log("Done.")
        start(worker)

    def do_cfg_revert():
        if edit_state["name"]:
            show_preview(edit_state["name"], edit_state["orig"], edit_state.get("dash"))

    def selected_cfg_names() -> List[str]:
        return [cfg_tree.item(i, "values")[0] for i in cfg_tree.selection()
                if cfg_tree.item(i, "values")[2] != "missing"]

    def refresh_configs(dev: IC7Device):
        rows = dev.list_configs()
        config_rows[:] = rows
        ui(fill_cfg_tree)
        return rows

    def do_cfg_refresh():
        def worker():
            if not gui_preflight():
                return
            with IC7Device(log, confirm) as dev:
                dev.check_version()
                rows = refresh_configs(dev)
            log(f"{sum(1 for r in rows if r['size'] is not None)} settings file(s) in {SCREEN_CONFIGS_DIR}")
        start(worker)

    def on_cfg_select(_evt=None):
        names = selected_cfg_names()
        if len(names) != 1 or state["busy"]:
            return
        name = names[0]
        if name == edit_state["name"]:
            return
        if not discard_edits_ok():
            return

        row = next((r for r in config_rows if r["name"] == name), None)
        dash = row["dashes"][0] if row and row["dashes"] else None
        enc = bool(row and row.get("enc"))

        def worker():
            with IC7Device(log, confirm) as dev:
                text = dev.read_config(name)
                if enc:
                    ui(show_preview, name, text, dash, True)
                    return
                if dash and dash not in cfg_map:
                    try:
                        qml = dev.read_dash_qml(dash)
                        cfg_map[dash] = parse_config_map(qml)
                        cfg_props[dash] = qml_props(qml)
                        if not is_json_config(name):
                            log(f"  {dash}.qml: {len(cfg_map[dash])} settings lines mapped to properties")
                    except Exception as e:  # annotation is best-effort
                        cfg_map[dash] = {}
                        log(f"  could not read {dash}.qml for annotations: {e}")
            ui(show_preview, name, text, dash)
        # Lightweight: no preflight chatter, no progress reset.
        start(worker, reset_progress=False)

    def do_cfg_download(all_files: bool):
        names = [r["name"] for r in config_rows if r["size"] is not None] if all_files else selected_cfg_names()
        if not names:
            messagebox.showinfo(APP_NAME, "Nothing to download — refresh first, then select files.", parent=root)
            return
        folder = filedialog.askdirectory(title="Save settings files to…", parent=root)
        if not folder:
            return
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        dest = os.path.join(folder, f"IC7_screen_configs_{stamp}") if all_files else folder

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm, set_progress) as dev:
                saved = dev.download_configs(names, dest)
            ui(lambda: messagebox.showinfo(APP_NAME, f"Saved {len(saved)} file(s) to\n{dest}", parent=root))
        start(worker)

    def do_cfg_backup():
        names = [r["name"] for r in config_rows if r["size"] is not None]
        if not names:
            messagebox.showinfo(APP_NAME, "Nothing to back up — refresh first.", parent=root)
            return
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        dest = filedialog.asksaveasfilename(title="Save settings backup as…", initialfile=f"GARW_settings_{stamp}.zip",
                                            defaultextension=".zip", filetypes=[("Zip archive", "*.zip")], parent=root)
        if not dest:
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            import tempfile
            import shutil
            tmp = tempfile.mkdtemp(prefix="garw_cfg_")
            try:
                with IC7Device(log, confirm, set_progress) as dev:
                    dev.check_version()
                    saved = dev.download_configs(names, tmp)
                    manifest = {"app": f"{APP_NAME} {APP_VERSION}", "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "device": HOST, "configs_dir": SCREEN_CONFIGS_DIR,
                                "files": [os.path.basename(p) for p in saved],
                                "dash_for_file": {r["name"]: r.get("dashes", []) for r in config_rows if r["size"] is not None}}
                with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
                    for pth in saved:
                        zf.write(pth, "screen_configs/" + os.path.basename(pth))
                    zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            log(f"Backed up {len(saved)} settings file(s) → {dest}")
            ui(lambda: messagebox.showinfo(APP_NAME, f"Backed up {len(saved)} settings file(s) to\n{dest}\n\n"
                                                      "Use 'Restore from .zip…' to put them back.", parent=root))
        start(worker)

    def do_cfg_restore():
        src = filedialog.askopenfilename(title="Settings backup to restore", filetypes=[("Zip archive", "*.zip"), ("All files", "*.*")], parent=root)
        if not src:
            return
        try:
            with zipfile.ZipFile(src) as zf:
                members = [n for n in zf.namelist() if n.startswith("screen_configs/") and not n.endswith("/")
                           and "/" not in n[len("screen_configs/"):] and not os.path.basename(n).startswith(".")]
                manifest = json.loads(zf.read("manifest.json")) if "manifest.json" in zf.namelist() else {}
        except (zipfile.BadZipFile, OSError, ValueError) as e:
            messagebox.showerror(APP_NAME, f"Not a settings backup: {e}", parent=root)
            return
        if not members:
            messagebox.showerror(APP_NAME, "This zip has no screen_configs/ folder — it isn't a GARW Genie settings backup.", parent=root)
            return
        names = [os.path.basename(n) for n in members]
        when = _fmt_date(manifest.get("created")) if manifest.get("created") else "unknown date"
        if not messagebox.askyesno(
                "Restore settings?",
                f"Backup from {when} ({manifest.get('app', 'unknown app')}).\n\nRestore {len(names)} settings file(s) to "
                f"{SCREEN_CONFIGS_DIR} on the device, replacing what's there?\n\n  " + "\n  ".join(names[:12])
                + ("\n  …" if len(names) > 12 else ""), icon="warning", parent=root):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            import tempfile
            import shutil
            tmp = tempfile.mkdtemp(prefix="garw_cfg_")
            try:
                paths = []
                with zipfile.ZipFile(src) as zf:
                    for n in members:
                        dst = os.path.join(tmp, os.path.basename(n))
                        with open(dst, "wb") as fh:
                            fh.write(zf.read(n))
                        paths.append(dst)
                log("=" * 60)
                log(f"RESTORE SETTINGS from {os.path.basename(src)} ({len(paths)} files)")
                with IC7Device(log, lambda t, m: True, set_progress) as dev:   # already confirmed above
                    dev.check_version()
                    sent = dev.upload_configs(paths)
                    refresh_configs(dev)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            if sent:
                reload_dash_settings()
            log(f"Restored {len(sent)} settings file(s).")
            ui(lambda: messagebox.showinfo(APP_NAME, f"Restored {len(sent)} settings file(s) from\n{os.path.basename(src)}", parent=root))
        start(worker)

    def do_cfg_upload():
        paths = filedialog.askopenfilenames(title="Settings file(s) to upload",
                                            filetypes=[("Settings files", "*.txt *.cfg *.json *.ini"), ("All files", "*.*")])
        if not paths:
            return
        bad = []
        for p in paths:
            if is_json_config(p):
                try:
                    with open(p, "r", encoding="utf-8") as fh:
                        why = json_problem(fh.read())
                except (OSError, UnicodeDecodeError) as e:
                    why = str(e)
                if why:
                    bad.append(f"{os.path.basename(p)} — {why}")
        if bad:
            messagebox.showerror(APP_NAME, "Not uploaded — these aren't valid JSON, so the dash couldn't read them:\n\n"
                                 + "\n".join(bad), parent=root)
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm, set_progress) as dev:
                dev.check_version()
                sent = dev.upload_configs(list(paths))
                refresh_configs(dev)
            if sent:
                reload_dash_settings()
            log("Done.")
        start(worker)

    def do_cfg_delete():
        names = selected_cfg_names()
        if not names:
            messagebox.showinfo(APP_NAME, "Select one or more settings files to delete (files marked 'missing' "
                                          "aren't on the unit).", parent=root)
            return
        if edit_state["name"] in names and edit_state["dirty"] and not discard_edits_ok():
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.check_version()
                removed = dev.delete_configs(names)
                refresh_configs(dev)
            if edit_state["name"] in removed:
                def clear():
                    preview.configure(state="normal")
                    preview.delete("1.0", "end")
                    preview.edit_modified(False)
                    edit_state.update(name=None, orig="", dirty=False, dash=None, enc=False)
                    preview.configure(state="disabled")
                    gutter.configure(state="normal")
                    gutter.delete("1.0", "end")
                    gutter.configure(state="disabled")
                    preview_title.configure(text="Select a file to edit it")
                    detail_lbl.configure(text="Select a file: each line is shown with the dash property it feeds.")
                    update_edit_buttons()
                ui(clear)
            log("Done.")
        start(worker)

    cfg_del_btn.configure(command=do_cfg_delete)
    cfg_refresh_btn.configure(command=do_cfg_refresh)
    cfg_dl_btn.configure(command=lambda: do_cfg_download(False))
    cfg_dl_all_btn.configure(command=lambda: do_cfg_download(True))
    cfg_backup_btn.configure(command=do_cfg_backup)
    cfg_restore_btn.configure(command=do_cfg_restore)
    cfg_up_btn.configure(command=do_cfg_upload)
    cfg_tree.bind("<<TreeviewSelect>>", on_cfg_select)
    preview.bind("<<Modified>>", on_preview_modified)
    for ev in ("<KeyRelease>", "<ButtonRelease-1>"):
        preview.bind(ev, highlight_current_line, add="+")
    gutter.bind("<Button-1>", lambda e: (preview.mark_set("insert", f"{gutter.index(f'@{e.x},{e.y}').split('.')[0]}.0"),
                                         preview.focus_set(), highlight_current_line(), "break")[-1])
    preview.bind("<Command-s>", lambda e: (do_cfg_save(), "break")[1])
    preview.bind("<Control-s>", lambda e: (do_cfg_save(), "break")[1])
    cfg_save_btn.configure(command=do_cfg_save)
    cfg_revert_btn.configure(command=do_cfg_revert)

    finish_page(page_cfg, tab_cfg)
    tab_cfg = page_cfg
    # ---------- Tab: Boot & Logo Screens (branding assets) ----------
    # The tab scrolls vertically so nothing is cut off on small screens / big system fonts.
    assets_canvas = tk.Canvas(tab_assets, bg=P["panel"], highlightthickness=0, bd=0)
    assets_vsb = ttk.Scrollbar(tab_assets, orient="vertical", command=assets_canvas.yview)
    assets_canvas.configure(yscrollcommand=assets_vsb.set)
    assets_canvas.pack(side="left", fill="both", expand=True)
    assets_body = ttk.Frame(assets_canvas)
    _assets_win = assets_canvas.create_window((0, 0), window=assets_body, anchor="nw")

    def _assets_resize(_e=None):
        assets_canvas.configure(scrollregion=assets_canvas.bbox("all"))
        assets_canvas.itemconfigure(_assets_win, width=assets_canvas.winfo_width())
        if assets_body.winfo_reqheight() > assets_canvas.winfo_height():
            assets_vsb.pack(side="right", fill="y")
        else:
            assets_vsb.pack_forget()
            assets_canvas.yview_moveto(0)
    assets_body.bind("<Configure>", _assets_resize)
    assets_canvas.bind("<Configure>", _assets_resize)

    def _assets_wheel(e):
        if assets_body.winfo_reqheight() > assets_canvas.winfo_height():
            assets_canvas.yview_scroll(-1 if (e.delta > 0 or e.num == 4) else 1, "units")
    for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        assets_canvas.bind(ev, _assets_wheel)
        assets_body.bind(ev, _assets_wheel)
    tab_assets_outer, tab_assets = tab_assets, assets_body
    ttk.Label(tab_assets, style="Muted.TLabel", wraplength=900, justify="left",
              text=f"Optional files in {ASSETS_DIR} ({LEGACY_ASSETS_DIR} on v4). The ignition-on welcome is EITHER the boot logo "
                   "OR the welcome video; pick which on the device under Main OS settings → Startup (hold L or R ≈2 s)."
              ).grid(row=0, column=0, sticky="w", pady=(0, 4))
    asset_rows: Dict[str, dict] = {}
    asset_preview, set_asset_preview = preview_panel(tab_assets, "Pick an image to preview it here")
    asset_preview.grid(row=0, column=1, rowspan=len(DEVICE_ASSETS) + 1, sticky="n", padx=(16, 0))
    asset_state: Dict[str, Optional[dict]] = {}
    fit_var = tk.StringVar(value={"letterbox": IMAGE_FIT_MODES[0], "crop": IMAGE_FIT_MODES[1], "stretch": IMAGE_FIT_MODES[2]}
                           .get(cfg.get("image_fit", "letterbox"), IMAGE_FIT_MODES[0]))
    fit_boxes: List[ttk.Combobox] = []

    def asset_device_text(fname: str) -> str:
        st = asset_state.get(fname, "?")
        if st == "?":
            return "On device: (not read yet)"
        if st is None:
            return "On device: — not present"
        dims = f", {st['dims'][0]}×{st['dims'][1]}" if st.get("dims") else ""
        codec = f" {st['codec']}" if st.get("codec") else ""
        return f"On device: ✓ {st['size'] / 1024:.0f} KB{codec}{dims}"

    for i, (key, title, fname, kind, limit, blurb, menu) in enumerate(DEVICE_ASSETS, start=1):
        # Two compact rows per asset:  [entry][Browse][Upload][fit ▾]   /   status …  On device … [View][Save]
        box = ttk.LabelFrame(tab_assets, text=f"  {title} — {blurb}  ", padding=(8, 0, 8, 6))
        box.grid(row=i, column=0, sticky="ew", pady=(0, 4))
        box.columnconfigure(0, weight=1)
        req = (f"{fname} · 800×480 PNG (any image is converted)" if kind == "png"
               else f"{fname} · H.264 MP4, 800×480, under {limit / 1024 / 1024:.0f} MB (other videos are converted)")
        var = tk.StringVar()
        ent = ttk.Entry(box, textvariable=var, width=40)
        ent.grid(row=0, column=0, sticky="ew", pady=(4, 0))
        browse = ttk.Button(box, text="Browse…", width=9)
        browse.grid(row=0, column=1, padx=(6, 0), pady=(4, 0))
        up = ttk.Button(box, text=f"Upload {fname}", style="Accent.TButton", state="disabled", width=20)
        up.grid(row=0, column=2, padx=(6, 0), pady=(4, 0))
        fit_box = ttk.Combobox(box, textvariable=fit_var, values=IMAGE_FIT_MODES, state="readonly", width=19)
        fit_box.grid(row=0, column=3, padx=(6, 0), pady=(4, 0))
        fit_boxes.append(fit_box)
        info = ttk.Label(box, text=f"Select a file — {req}", style="Muted.TLabel", wraplength=560, justify="left")
        info.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
        ondev = ttk.Label(box, text=asset_device_text(fname), style="Muted.TLabel")
        ondev.grid(row=1, column=2, sticky="e", pady=(3, 0), padx=(6, 0))
        btns = ttk.Frame(box)
        btns.grid(row=1, column=3, sticky="e", padx=(6, 0), pady=(3, 0))
        show = ttk.Button(btns, text="View", width=5, state="disabled")
        show.pack(side="left")
        save = ttk.Button(btns, text="Save…", width=6, state="disabled")
        save.pack(side="left", padx=(4, 0))
        asset_rows[key] = {"key": key, "var": var, "entry": ent, "browse": browse, "upload": up, "info": info,
                           "ondev": ondev, "show": show, "save": save, "fname": fname, "kind": kind,
                           "limit": limit, "title": title, "ok": False, "menu": menu, "req": req, "fit": fit_box}
    ttk.Label(tab_assets, style="Muted.TLabel",
              text="Image fit (the dropdown): letterbox = black bars, nothing lost · fill & crop = edges trimmed · stretch = distorted to fit"
              ).grid(row=len(DEVICE_ASSETS) + 1, column=0, sticky="w")

    def asset_fit(key: str = "") -> str:
        mode = {IMAGE_FIT_MODES[0]: "letterbox", IMAGE_FIT_MODES[1]: "crop", IMAGE_FIT_MODES[2]: "stretch"}.get(fit_var.get(), "letterbox")
        if cfg.get("image_fit") != mode:
            cfg["image_fit"] = mode
            try:
                save_config(cfg)
            except OSError:
                pass
        return mode

    def fit_changed(_e=None):
        for k, r in asset_rows.items():   # re-convert whatever is selected so the previews update
            if r["var"].get().strip():
                asset_inspect(k)
    for _fb in fit_boxes:
        _fb.bind("<<ComboboxSelected>>", fit_changed)

    def asset_inspect(key: str):
        r = asset_rows[key]
        path = r["var"].get().strip().strip('"')
        if r["kind"] == "mp4" and path and os.path.isfile(path):
            r["info"].configure(text="Checking / converting the video … (this can take a little while)", style="Muted.TLabel")
            root.configure(cursor="watch")
            root.update_idletasks()
        try:
            ok, msg, upload_path = check_asset_file(path, r["kind"], r["limit"], r["fname"], asset_fit(key))
        finally:
            root.configure(cursor="")
        r["ok"] = ok
        r["upload_path"] = upload_path
        r["info"].configure(text=msg if path else f"Select a file — {r['req']}",
                            style="Ok.TLabel" if ok else ("Err.TLabel" if path else "Muted.TLabel"))
        r["upload"].configure(state="normal" if ok and not state["busy"] and mon.get("unit") else "disabled")
        if ok and r["kind"] == "png":
            with open(upload_path, "rb") as fh:
                set_asset_preview(fh.read(), f"{r['title']} — {os.path.basename(path)}"
                                  + (" (converted, as it will appear)" if upload_path != path else " (local file)"))
        elif ok:
            still = video_still_png(upload_path)
            if still:
                set_asset_preview(still, f"{r['title']} — {os.path.basename(path)} (a frame at 1 s"
                                  + (", converted, as it will appear)" if upload_path != path else ")"))
            else:
                set_asset_preview(None, "", f"{os.path.basename(path)}\nMP4 selected — no preview without ffmpeg.")

    def asset_browse(key: str):
        r = asset_rows[key]
        ft = ([("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff")] if r["kind"] == "png"
              else [("Videos", "*.mp4 *.m4v *.mov *.webm *.mkv *.avi *.gif")])
        path = filedialog.askopenfilename(title=f"Select {r['title']} ({r['fname']})", filetypes=ft + [("All files", "*.*")])
        if path:
            r["var"].set(path)
            asset_inspect(key)

    def asset_refresh_status(dev: Optional[IC7Device] = None):
        """Read which assets exist on the unit (called from worker threads)."""
        def apply(st):
            asset_state.clear()
            asset_state.update(st)
            for r in asset_rows.values():
                r["ondev"].configure(text=asset_device_text(r["fname"]))
                r["show"].configure(state="normal" if st.get(r["fname"]) else "disabled")
                r["save"].configure(state="normal" if st.get(r["fname"]) else "disabled")
        if dev is not None:
            ui(apply, dev.asset_status())
        else:
            with IC7Device(log, confirm) as d:
                ui(apply, d.asset_status())

    def asset_show_current(key: str):
        r = asset_rows[key]

        def worker():
            with IC7Device(log, confirm) as dev:
                data = dev.read_asset(r["fname"])
            if data and r["kind"] == "mp4":
                still = video_still_png(data)
                if still:
                    ui(set_asset_preview, still, f"{r['title']} — {r['fname']} on the device (a frame at 1 s)")
                else:
                    ui(set_asset_preview, None, "", f"{r['fname']} is on the device ({len(data) / 1024:.0f} KB) — "
                                                    "no preview without ffmpeg.")
            elif data:
                ui(set_asset_preview, data, f"{r['title']} — {r['fname']} (currently on the device)")
            else:
                ui(set_asset_preview, None, "", f"{r['fname']} is not on the device.")
        start(worker)

    def asset_save_current(key: str):
        r = asset_rows[key]
        ext = ".png" if r["kind"] == "png" else ".mp4"
        dest = filedialog.asksaveasfilename(title=f"Save {r['fname']} from the device", initialfile=r["fname"],
                                            defaultextension=ext, filetypes=[(r["kind"].upper(), "*" + ext), ("All files", "*.*")])
        if not dest:
            return

        def worker():
            with IC7Device(log, confirm) as dev:
                data = dev.read_asset(r["fname"])
            if not data:
                raise RuntimeError(f"{r['fname']} is not on the device.")
            with open(dest, "wb") as fh:
                fh.write(data)
            log(f"Saved {r['fname']} from the device → {dest}  ({len(data):,} bytes)")
            if r["kind"] == "png":
                ui(set_asset_preview, data, f"{r['title']} — saved to {os.path.basename(dest)}")
        start(worker)

    def asset_upload(key: str):
        r = asset_rows[key]
        chosen = r["var"].get().strip().strip('"')
        ok, msg, path = check_asset_file(chosen, r["kind"], r["limit"], r["fname"], asset_fit(key))
        if not ok:
            messagebox.showerror(APP_NAME, msg, parent=root)
            return
        if path != chosen:
            log(f"{os.path.basename(chosen)} was converted for the device: {msg}")

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log(f"{r['title'].upper()}: {os.path.basename(path)} → {r['fname']}")
            with IC7Device(log, confirm) as dev:
                # no v5 gate here: the boot/welcome/ignition-off files exist on v4 units too
                remote = dev.upload_asset(path, r["fname"])
                asset_refresh_status(dev)
                log("Restarting the GARW binary so it picks the file up …")
                try:
                    dev.restart_dash_app()
                    restarted = "and the GARW binary restarted"
                except Exception as e:   # the upload itself succeeded — don't present this as a failure
                    log(f"WARNING: could not restart the GARW binary ({e}). Use 'Reboot device' if the file isn't picked up.")
                    restarted = "(the GARW binary could not be restarted — reboot the device if the file isn't picked up)"
            log(f"Done. {r['title']} is now on the device at {remote}.")

            def finished(name=os.path.basename(chosen)):
                # clear the field so the same file can't be sent twice by accident, and show it's done
                r["var"].set("")
                r["ok"] = False
                r["upload_path"] = None
                r["info"].configure(text=f"✓ Uploaded {name} as {r['fname']}  —  {asset_device_text(r['fname'])[len('On device: '):]}",
                                    style="Ok.TLabel")
                r["upload"].configure(text="✓ Uploaded", state="disabled")
                set_asset_preview(None, "", f"{r['title']} uploaded.\nPick another file or use View to see it on the device.")

                def reset_button():
                    r["upload"].configure(text=f"Upload {r['fname']}")
                root.after(8000, reset_button)
            ui(finished)
            # Firmware 6.13+: the setting that switches the file on can be changed from here
            found = None
            if settings_support["ok"]:
                data = vehicle_json(HOST, "GET", "/settings", timeout=6)
                if isinstance(data.get("settings"), list):
                    found = find_asset_setting(data["settings"], r["key"])
            ui(asset_switch_on, r, remote, restarted, found)
        start(worker)

    def asset_switch_on(r, remote, restarted, found):
        """After an upload: offer to switch the IC7 setting that shows the file (6.13+), else say where it is."""
        either = ("\nThe device shows either the boot logo or the welcome video, not both — this setting picks which."
                  if r["key"] != "logo" else "")
        if found is None:
            log("REMINDER: " + ASSET_ENABLE_HINT)
            messagebox.showinfo(
                APP_NAME,
                f"{r['title']} uploaded to {remote} {restarted}.\n\n"
                "Now switch it on, on the device:\n"
                "  1. Open Main OS settings — hold L or R for about 2 s (the Controller tab's L/R buttons do this).\n"
                f"  2. Go to {r['menu']}.\n"
                f"  3. Select the {r['title'].lower()}.{either}",
                parent=root)
            return
        setting, choice = found
        label = setting.get("label") or setting.get("id")
        now = next((str(c.get("label")) for c in setting.get("choices") or [] if c.get("value") == setting.get("value")),
                   str(setting.get("value")))
        if setting.get("value") == choice.get("value"):
            messagebox.showinfo(APP_NAME, f"{r['title']} uploaded to {remote} {restarted}.\n\n"
                                          f"'{label}' is already set to {choice.get('label')}, so it shows from now on.",
                                parent=root)
            return
        if not messagebox.askyesno(APP_NAME, f"{r['title']} uploaded to {remote} {restarted}.\n\n"
                                             f"'{label}' on the IC7 is set to {now}. Switch it to {choice.get('label')} "
                                             f"so the {r['title'].lower()} is shown?{either}", parent=root):
            log(f"Left '{label}' at {now} — change it in IC7 Settings or the device menu ({r['menu']}).")
            return

        def worker():
            reply = vehicle_json(HOST, "POST", "/settings", json.dumps({setting["id"]: choice["value"]}).encode("utf-8"))
            if not reply.get("ok"):
                msg = reply.get("error") or "refused"
                log(f"ERROR: the IC7 did not change '{label}': {msg}")
                ui(lambda: messagebox.showerror(APP_NAME, f"The IC7 did not change '{label}':\n\n{msg}\n\n"
                                                          f"Set it in IC7 Settings or the device menu ({r['menu']}).",
                                                parent=root))
                return
            log(f"Done — '{label}' set to {choice.get('label')} on the IC7.")
            ui(ic7_load_quietly)              # the IC7 Settings tab shows the new value (unless it has edits)
        threading.Thread(target=worker, daemon=True).start()

    for key, r in asset_rows.items():
        r["browse"].configure(command=lambda k=key: asset_browse(k))
        r["upload"].configure(command=lambda k=key: asset_upload(k))
        r["show"].configure(command=lambda k=key: asset_show_current(k))
        r["save"].configure(command=lambda k=key: asset_save_current(k))
        r["entry"].bind("<Return>", lambda e, k=key: asset_inspect(k))
        r["entry"].bind("<FocusOut>", lambda e, k=key: asset_inspect(k))
    # -- any file, to a folder the user picks (custom dash images, logos, fonts …) --
    any_box = ttk.LabelFrame(tab_assets, text="  Upload a file — any file, to a folder you choose on the device  ",
                             padding=(8, 0, 8, 6))
    any_box.grid(row=len(DEVICE_ASSETS) + 2, column=0, sticky="ew", pady=(12, 4))
    any_box.columnconfigure(1, weight=1)
    any_file_var = tk.StringVar()
    any_dir_var = tk.StringVar(value=cfg.get("any_upload_dir") or LIBRARY_DIR)
    ttk.Label(any_box, text="File").grid(row=0, column=0, sticky="w", pady=(4, 0))
    any_file_ent = ttk.Entry(any_box, textvariable=any_file_var)
    any_file_ent.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(4, 0))
    any_browse_btn = ttk.Button(any_box, text="Browse…")
    any_browse_btn.grid(row=0, column=2, sticky="ew", padx=(6, 0), pady=(4, 0))
    ttk.Label(any_box, text="Device folder").grid(row=1, column=0, sticky="w", pady=(4, 0))
    any_dir_ent = ttk.Entry(any_box, textvariable=any_dir_var)
    any_dir_ent.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(4, 0))
    any_choose_btn = ttk.Button(any_box, text="Choose on device…")
    any_choose_btn.grid(row=1, column=2, sticky="ew", padx=(6, 0), pady=(4, 0))
    any_up_btn = ttk.Button(any_box, text="Upload", style="Accent.TButton")
    any_up_btn.grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=(4, 0))
    any_info = ttk.Label(any_box, style="Muted.TLabel", wraplength=720, justify="left")
    any_info.grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))
    ANY_HINT = (f"Copied exactly as it is (no conversion), keeping its name. For example an image for your own dash: "
                f"{LIBRARY_DIR}/MyDash/images.")

    def any_dir_note(*_):
        d = "/" + any_dir_var.get().strip().strip("/")
        parts = d.split("/")
        inside_dash = d.startswith(LIBRARY_DIR + "/") and len(parts) > len(LIBRARY_DIR.split("/"))
        any_info.configure(
            text=(f"Note: {LIBRARY_DIR}/{parts[len(LIBRARY_DIR.split('/'))]} is a dash folder — it's replaced when that "
                  "dash is installed or updated, which removes files added here. Keep a copy, or put the file in its "
                  "own folder and point the dash at it." if inside_dash else ANY_HINT),
            style="Warn.TLabel" if inside_dash else "Muted.TLabel")
    any_dir_var.trace_add("write", any_dir_note)
    any_dir_note()

    def any_browse():
        path = filedialog.askopenfilename(title="File to upload to the device", parent=root)
        if path:
            any_file_var.set(path)

    def any_choose_dir():
        """Browse the device's folders and pick one (one SSH session for the life of the dialog)."""
        dev = IC7Device(log, confirm)
        try:
            dev.connect()
        except Exception as e:                      # noqa: BLE001
            messagebox.showerror(APP_NAME, f"Couldn't connect to the GARW device at {HOST}:\n\n{e}", parent=root)
            return
        dlg = tk.Toplevel(root)
        dlg.title("Choose a folder on the device")
        dlg.configure(bg=P["bg"])
        dlg.transient(root)
        dlg.geometry(f"+{root.winfo_rootx() + 200}+{root.winfo_rooty() + 140}")
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        cur = {"path": "/"}
        path_lbl = ttk.Label(frm, font=mono)
        path_lbl.grid(row=0, column=0, columnspan=4, sticky="w")
        lb = tk.Listbox(frm, height=14, width=48, activestyle="none", bg=P["field"], fg=P["text"],
                        selectbackground=P["sel"], highlightthickness=0, relief="flat", font=mono)
        lb.grid(row=1, column=0, columnspan=4, sticky="nsew", pady=(6, 0))
        frm.rowconfigure(1, weight=1)
        frm.columnconfigure(0, weight=1)

        def load(path: str) -> bool:
            try:
                names = dev.list_remote_dirs(path)
            except Exception as e:                  # noqa: BLE001
                messagebox.showerror(APP_NAME, f"Can't open {path} on the device: {e}", parent=dlg)
                return False
            cur["path"] = path
            path_lbl.configure(text=path)
            lb.delete(0, "end")
            if path != "/":
                lb.insert("end", "..")
            for n in names:
                lb.insert("end", n + "/")
            return True

        def enter(_e=None):
            sel = lb.curselection()
            if not sel:
                return
            name = lb.get(sel[0])
            if name == "..":
                load(cur["path"].rsplit("/", 1)[0] or "/")
            else:
                load(cur["path"].rstrip("/") + "/" + name.rstrip("/"))

        def new_folder():
            name = ask_string(root, tk, ttk, "New folder", f"New folder inside {cur['path']}:")
            if not name:
                return
            name = name.strip().strip("/")
            if not name or "/" in name or name in (".", ".."):
                messagebox.showerror(APP_NAME, "Use a plain folder name (no slashes).", parent=dlg)
                return
            target = cur["path"].rstrip("/") + "/" + name
            rc, _, err = dev._run(f"mkdir -p {_sq(target)}")
            if rc != 0:
                messagebox.showerror(APP_NAME, f"Couldn't create {target}: {err.strip()}", parent=dlg)
                return
            log(f"Created folder {target} on the device.")
            load(target)

        def close():
            dev.close()
            dlg.destroy()

        def use():
            any_dir_var.set(cur["path"])
            close()
        btns = ttk.Frame(frm)
        btns.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        ttk.Button(btns, text="Up", command=lambda: load(cur["path"].rsplit("/", 1)[0] or "/")).pack(side="left")
        ttk.Button(btns, text="New folder…", command=new_folder).pack(side="left", padx=(6, 0))
        ttk.Button(btns, text="Cancel", command=close).pack(side="right")
        ttk.Button(btns, text="Use this folder", style="Accent.TButton", command=use).pack(side="right", padx=(0, 6))
        lb.bind("<Double-1>", enter)
        lb.bind("<Return>", enter)
        dlg.protocol("WM_DELETE_WINDOW", close)
        start_path = "/" + any_dir_var.get().strip().strip("/")
        for p_ in (start_path, start_path.rsplit("/", 1)[0] or "/", "/opt/IC7", "/"):
            if dev._remote_exists(p_) and load(p_):
                break
        dlg.grab_set()

    def any_upload():
        path = any_file_var.get().strip().strip('"')
        folder = any_dir_var.get().strip()
        if not path or not os.path.isfile(path):
            messagebox.showerror(APP_NAME, "Pick a file to upload first.", parent=root)
            return
        if not folder.startswith("/"):
            messagebox.showerror(APP_NAME, "The device folder must be a full path starting with /, e.g. "
                                           f"{LIBRARY_DIR}/MyDash/images.", parent=root)
            return
        folder = "/" + folder.strip("/")
        if not (folder == "/opt" or folder.startswith("/opt/") or folder.startswith("/mnt/") or folder.startswith("/media/")) \
                and not messagebox.askyesno(
                    "Upload outside /opt?", f"{folder} is outside the GARW's app folders. Files there can affect the "
                    "device's own system.\n\nUpload anyway?", icon="warning", parent=root):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log(f"UPLOAD FILE: {os.path.basename(path)} → {folder}")
            with IC7Device(log, confirm, set_progress) as dev:
                remote = dev.upload_file_to(path, folder)
            cfg["any_upload_dir"] = folder
            save_config(cfg)

            def finished():
                any_file_var.set("")
                any_info.configure(text=f"✓ Uploaded to {remote}", style="Ok.TLabel")
                root.after(10000, any_dir_note)
            ui(finished)
            log("Done.")
        start(worker)

    any_browse_btn.configure(command=any_browse)
    any_choose_btn.configure(command=any_choose_dir)
    any_up_btn.configure(command=any_upload)

    tab_assets.columnconfigure(0, weight=1)
    tab_assets = tab_assets_outer   # DEVICE_TABS / nb.tab() refer to the notebook page itself

    # ---------- Tab 5: Firmware + system info ----------
    page_fw, tab_fw = tab_fw, scroll_page(tab_fw)
    ttk.Label(tab_fw, text="System information", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
    sys_tree = ttk.Treeview(tab_fw, columns=("k", "v"), show="", selectmode="none", height=12)
    sys_tree.column("k", width=150, anchor="w", stretch=False)
    sys_tree.column("v", width=420, anchor="w", stretch=True)
    sys_tree.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
    sys_sb = ttk.Scrollbar(tab_fw, command=sys_tree.yview)
    sys_sb.grid(row=1, column=0, sticky="nse", pady=(6, 0))
    sys_tree.configure(yscrollcommand=sys_sb.set)
    sys_btns = ttk.Frame(tab_fw)
    sys_btns.grid(row=2, column=0, sticky="w", pady=(10, 0))
    sys_btn = ttk.Button(sys_btns, text="Read system info")
    sys_btn.pack(side="left")
    ssh_btn = ttk.Button(sys_btns, text="Open SSH")
    ssh_btn.pack(side="left", padx=(8, 0))
    usb_btn = ttk.Button(sys_btns, text="USB devices…")
    usb_btn.pack(side="left", padx=(8, 0))
    reboot_btn = ttk.Button(sys_btns, text="Reboot device", style="Danger.TButton")
    reboot_btn.pack(side="left", padx=(18, 0))

    fw_box = ttk.Frame(tab_fw, padding=(16, 0, 0, 0))
    fw_box.grid(row=0, column=1, rowspan=3, sticky="nsew")
    ttk.Label(fw_box, text="Firmware update", style="Muted.TLabel").pack(anchor="w")
    ttk.Label(fw_box, style="Muted.TLabel", wraplength=300, justify="left",
              text=f"Takes a GARW firmware package — a .zip holding <name>.tar.cpt (or the .tar.cpt itself). "
                   f"It is uploaded to {FIRMWARE_SCRATCH} on the unit, decrypted there with ccrypt, unpacked, "
                   "and its own 'run' installer is executed. The unit then reboots. "
                   "Works on v4 units (this is how you get to v5).").pack(anchor="w", pady=(6, 10))
    fw_var = tk.StringVar()
    fw_row = ttk.Frame(fw_box)
    fw_row.pack(fill="x")
    fw_entry = ttk.Entry(fw_row, textvariable=fw_var)
    fw_entry.pack(side="left", fill="x", expand=True)
    fw_browse_btn = ttk.Button(fw_row, text="Browse…")
    fw_browse_btn.pack(side="left", padx=(6, 0))
    fw_info = ttk.Label(fw_box, style="Muted.TLabel", wraplength=300, justify="left",
                        text="Select a firmware package.")
    fw_info.pack(anchor="w", pady=(8, 10))
    fw_step = ttk.Label(fw_box, text="", style="Warn.TLabel")
    fw_step.pack(anchor="w")
    fw_btn_row = ttk.Frame(fw_box)
    fw_btn_row.pack(fill="x", pady=(10, 0))
    fw_install_btn = ttk.Button(fw_btn_row, text="Install firmware…", style="Danger.TButton", state="disabled")
    fw_install_btn.pack(side="left")
    tab_fw.rowconfigure(1, weight=1)
    tab_fw.columnconfigure(0, weight=3)
    tab_fw.columnconfigure(1, weight=2)

    fw_body = tab_fw        # the scrolling body (tab_fw is pointed back at the page further down)

    def fw_cols(_e=None):
        # Tk shares a shortfall between weighted columns, so on a narrow window the firmware box would lose
        # width (squeezing its Browse… button) although only the info table beside it can usefully shrink.
        # Only then does the box stop taking a share; with room to spare the layout is the usual 3:2.
        try:
            short = fw_body.winfo_width() < fw_body.winfo_reqwidth()
            want = 0 if short else 2
            if int(fw_body.grid_columnconfigure(1, "weight")) != want:
                fw_body.columnconfigure(1, weight=want)
        except tk.TclError:
            pass
    fw_body.bind("<Configure>", fw_cols, add="+")

    def fill_sys_tree(info: List[Tuple[str, str]]):
        sys_tree.delete(*sys_tree.get_children())
        for k, v in info:
            sys_tree.insert("", "end", values=(k, v))

    def do_sysinfo():
        def worker():
            if not gui_preflight():
                return
            with IC7Device(log, confirm) as dev:
                info = dev.system_info()
            ui(fill_sys_tree, info)
            for k, v in info[:4]:
                log(f"  {k}: {v}")
            log("System info read.")
        start(worker)

    def inspect_firmware(path: str):
        fw_install_btn.configure(state="disabled")
        state["fw"] = None
        if not path or not os.path.isfile(path):
            fw_info.configure(text="Select a firmware package.")
            return
        try:
            size = os.path.getsize(path)
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as zf:
                    cpts = [n for n in zf.namelist() if n.lower().endswith(".tar.cpt") and not n.startswith("__MACOSX")]
                if len(cpts) != 1:
                    raise ValueError(f"expected one .tar.cpt inside, found {len(cpts)}")
                desc = f"✓ {os.path.basename(path)}  ({size / 1024 / 1024:.1f} MB)\n    contains {cpts[0]}"
            elif path.lower().endswith(".tar.cpt"):
                desc = f"✓ {os.path.basename(path)}  ({size / 1024 / 1024:.1f} MB, encrypted archive)"
            else:
                raise ValueError("not a .zip or .tar.cpt")
            local = IC7Device._local_ccrypt()
            desc += "\n    decrypt: on the unit" + (f" (local fallback: {local})" if local else " (no local ccrypt — unit must have it)")
            fw_info.configure(text=desc)
            state["fw"] = path
            fw_install_btn.configure(state="normal" if not state["busy"] else "disabled")
        except (ValueError, zipfile.BadZipFile) as e:
            fw_info.configure(text=f"✗ {os.path.basename(path)}: {e}")

    def fw_browse():
        path = filedialog.askopenfilename(title="Select firmware package",
                                          filetypes=[("Firmware", "*.zip *.cpt"), ("All files", "*.*")])
        if path:
            fw_var.set(path)
            inspect_firmware(path)

    def do_install_firmware():
        path = state.get("fw")
        if not path:
            return
        if not messagebox.askyesno(
                "Install firmware?",
                f"This will replace the GARW firmware on the unit using\n{os.path.basename(path)}\n\n"
                "Do NOT power off the cluster while it runs (a few minutes).\n"
                "Dashes in /opt/IC7/library are kept; stock settings files may be reset.\n\nContinue?",
                icon="warning", parent=root):
            return
        steps = {"upload": "① Uploading package…", "unpack": "② Decrypting and unpacking on the unit…",
                 "install": "③ Running installer — do not power off…", "verify": "④ Verifying…"}

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log(f"FIRMWARE UPDATE from {os.path.basename(path)}")
            try:
                with IC7Device(log, confirm, set_progress) as dev:
                    result = dev.install_firmware(path, on_step=lambda st: ui(fw_step.configure, {"text": steps.get(st, st)}))
                    if result["after"] == "both" and confirm(
                            "Remove old v4 folder?",
                            f"The unit now has both {BINARY_PATH} and the legacy {LEGACY_DIR}.\n"
                            "The stock installer leaves the old folder behind, but the tool treats "
                            "'both present' as an unexpected state.\n\nRemove /opt/Garw_IC7 now?"):
                        dev.remove_legacy_dir()
                    if result.get("rebooted"):          # web updater: the unit has already rebooted
                        if dev.client:
                            ui(fill_sys_tree, dev.system_info())
                    else:
                        info = dev.system_info()
                        ui(fill_sys_tree, info)
                        dev.reboot()
                ui(fw_step.configure, {"text": ""})
                v = f"v{result['display']}" if result.get("display") else ("v4" if result.get("v4") else "v5+")
                if result.get("after") == "unknown":
                    msg = ("The dash installed the update and restarted, but the unit didn't answer again in time, "
                           "so the new version couldn't be confirmed. Rejoin the GARW Wi-Fi and check System Info.")
                elif result.get("v4"):
                    msg = ("The installer ran, but the v4 app wasn't replaced — see the log.\nThe unit is rebooting."
                           if result.get("unchanged") else
                           f"Firmware updated to {v} (v4 firmware).\nThe unit is rebooting.\n\n"
                           "To reach v5, install the v4 → v5 package next.")
                elif result.get("unchanged"):
                    msg = f"The unit restarted but still reports {v}. See the log for the dash's update message."
                else:
                    msg = f"Firmware updated to {v}.\n" + ("The unit has restarted." if result.get("rebooted")
                                                          else "The unit is rebooting.")

                def done():
                    fw_var.set("")            # clear the package path so it can't be run twice by accident
                    inspect_firmware("")
                    messagebox.showinfo(APP_NAME, msg, parent=root)
                ui(done)
            except Exception:
                ui(lambda: fw_step.configure(text="✗ Update failed — see log. Do not power off; retry."))
                raise
        start(worker)

    fw_browse_btn.configure(command=fw_browse)
    fw_install_btn.configure(command=do_install_firmware)
    def do_open_ssh():
        creds_changed()                      # take a login still being typed in the header
        try:
            what, paste = open_ssh_terminal(HOST, PORT, USERNAME, PASSWORD)
        except Exception as e:               # noqa: BLE001
            log(f"Open SSH: {e}")
            messagebox.showerror(APP_NAME, str(e), parent=root)
            return
        if paste:
            root.clipboard_clear()
            root.clipboard_append(PASSWORD)
            what += " — if it asks for the password, paste it (right-click in a command window, ⌘V in Terminal)"
        log(what)

    sys_btn.configure(command=do_sysinfo)
    ssh_btn.configure(command=do_open_ssh)
    reboot_btn.configure(command=do_reboot)
    usb_btn.configure(command=lambda: show_usb_devices())
    fw_entry.bind("<Return>", lambda e: inspect_firmware(fw_var.get().strip().strip('"')))
    fw_entry.bind("<FocusOut>", lambda e: inspect_firmware(fw_var.get().strip().strip('"')))

    finish_page(page_fw, tab_fw)
    tab_fw = page_fw
    # ---------- Tab 6: Controller ----------
    ctl_log = {"last": None, "count": 0}

    def on_ctl_send(name, data):
        ctl_log["last"] = name
        ctl_log["count"] += 1
    ctl = Controller(on_send=on_ctl_send)
    ctl_state = {"active": False, "release_job": {}}

    # The tab scrolls (both ways, scrollbars only when needed) so small screens can still reach everything.
    # tab_ctl stays the notebook page — the tab-selection and keyboard code refer to it — and the controls
    # live in ctl_body inside a canvas.
    ctl_canvas = tk.Canvas(tab_ctl, bg=P["panel"], highlightthickness=0, bd=0)
    ctl_vsb = ttk.Scrollbar(tab_ctl, orient="vertical", command=ctl_canvas.yview)
    ctl_hsb = ttk.Scrollbar(tab_ctl, orient="horizontal", command=ctl_canvas.xview)
    ctl_canvas.configure(yscrollcommand=ctl_vsb.set, xscrollcommand=ctl_hsb.set)
    ctl_canvas.grid(row=0, column=0, sticky="nsew")
    tab_ctl.rowconfigure(0, weight=1)
    tab_ctl.columnconfigure(0, weight=1)
    ctl_body = ttk.Frame(ctl_canvas)
    _ctl_win = ctl_canvas.create_window((0, 0), window=ctl_body, anchor="nw")

    def _ctl_resize(_e=None):
        cw, ch = ctl_canvas.winfo_width(), ctl_canvas.winfo_height()
        bw, bh = ctl_body.winfo_reqwidth(), ctl_body.winfo_reqheight()
        ctl_canvas.itemconfigure(_ctl_win, width=max(cw, bw), height=max(ch, bh))
        ctl_canvas.configure(scrollregion=(0, 0, max(cw, bw), max(ch, bh)))
        for bar, need, kw, reset in ((ctl_vsb, bh > ch, dict(row=0, column=1, sticky="ns"), ctl_canvas.yview_moveto),
                                     (ctl_hsb, bw > cw, dict(row=1, column=0, sticky="ew"), ctl_canvas.xview_moveto)):
            if need:
                bar.grid(**kw)
            else:
                bar.grid_remove()
                reset(0)
    ctl_body.bind("<Configure>", _ctl_resize)
    ctl_canvas.bind("<Configure>", _ctl_resize)

    def _ctl_wheel(e):
        horizontal = bool(getattr(e, "state", 0) & 0x1)      # Shift + wheel scrolls sideways
        step = -1 if (getattr(e, "delta", 0) > 0 or getattr(e, "num", 0) == 4) else 1
        if horizontal and ctl_body.winfo_reqwidth() > ctl_canvas.winfo_width():
            ctl_canvas.xview_scroll(step, "units")
        elif not horizontal and ctl_body.winfo_reqheight() > ctl_canvas.winfo_height():
            ctl_canvas.yview_scroll(step, "units")

    def _ctl_bind_wheel(w):
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            w.bind(ev, _ctl_wheel, add="+")
        for c in w.winfo_children():
            _ctl_bind_wheel(c)

    # Which controller: the built-in UDP pad (every firmware) or the unit's own web controller page (newer firmware)
    ctl_mode = tk.StringVar(value=cfg.get("controller_mode") if cfg.get("controller_mode") in ("pad", "web") else "pad")
    mode_row = ttk.Frame(ctl_body)
    mode_row.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
    ttk.Label(mode_row, text="Controller:").pack(side="left", padx=(0, 8))
    ttk.Radiobutton(mode_row, text="Built-in pad (works with every firmware)", variable=ctl_mode,
                    value="pad").pack(side="left")
    ttk.Radiobutton(mode_row, text="The unit's web controller (newer firmware)", variable=ctl_mode,
                    value="web").pack(side="left", padx=(14, 0))

    ctl_desc = ttk.Label(ctl_body, style="Muted.TLabel", wraplength=420, justify="left",
              text=f"Drives the dash over Wi-Fi exactly like the old phone app: UDP to {HOST}:{CONTROL_PORT}. "
                   "Click the pad or use the keyboard while this tab is showing — arrow keys move, "
                   "S opens GARW settings, L / R hold Left / Right for 3 s to enter the OS main settings, "
                   "Esc releases everything.")
    ctl_desc.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 12))

    pad = ttk.Frame(ctl_body)
    pad.grid(row=2, column=0, sticky="n", padx=(20, 40))
    pad_btns = {}
    for name, glyph, r, c in (("up", "▲", 0, 1), ("left", "◀", 1, 0), ("right", "▶", 1, 2), ("down", "▼", 2, 1)):
        b = ttk.Button(pad, text=glyph, style="Pad.TButton", takefocus=False)
        b.grid(row=r, column=c, padx=4, pady=4, ipadx=14, ipady=14)
        pad_btns[name] = b
    centre = ttk.Label(pad, text="GARW", style="Muted.TLabel", anchor="center")
    centre.grid(row=1, column=1)

    seq = ttk.Frame(ctl_body)
    seq.grid(row=3, column=0, sticky="n", padx=(20, 40), pady=(14, 0))
    s_btn = ttk.Button(seq, text="S  ·  GARW settings", takefocus=False)
    s_btn.pack(fill="x", pady=2)
    holdl_btn = ttk.Button(seq, text=f"L  ·  hold ◀ {OS_SETTINGS_HOLD_S:g} s  (OS settings)", takefocus=False)
    holdl_btn.pack(fill="x", pady=2)
    holdr_btn = ttk.Button(seq, text=f"R  ·  hold ▶ {OS_SETTINGS_HOLD_S:g} s  (OS settings)", takefocus=False)
    holdr_btn.pack(fill="x", pady=2)
    cancel_btn = ttk.Button(seq, text="Esc  ·  release", style="Danger.TButton", takefocus=False)
    cancel_btn.pack(fill="x", pady=(8, 2))

    opts = ttk.Frame(ctl_body)
    opts.grid(row=2, column=1, rowspan=2, sticky="nw")
    ctl_active = tk.BooleanVar(value=False)
    ttk.Checkbutton(opts, text="Controller active (sends heartbeat)", variable=ctl_active).pack(anchor="w")
    ttk.Label(opts, style="Muted.TLabel", text="While ▲ / ▼ is held:").pack(anchor="w", pady=(12, 2))
    mode_var = tk.StringVar(value="repeat")
    ttk.Radiobutton(opts, text="Repeat taps  — values step quickly", variable=mode_var, value="repeat").pack(anchor="w")
    ttk.Radiobutton(opts, text="Hold  — one long press", variable=mode_var, value="hold").pack(anchor="w")
    ttk.Label(opts, style="Muted.TLabel", wraplength=300, justify="left",
              text="◀ / ▶ are always a real hold, so keeping one pressed for ≈2 s opens the OS settings "
                   "(the L and R buttons do a timed hold for you).").pack(anchor="w", pady=(4, 0))
    rate_row = ttk.Frame(opts)
    rate_row.pack(anchor="w", pady=(10, 0), fill="x")
    rate_lbl = ttk.Label(rate_row, style="Muted.TLabel", text="Repeat rate: 5 taps/s")
    rate_lbl.pack(anchor="w")
    rate_var = tk.DoubleVar(value=5.0)
    ttk.Scale(rate_row, from_=2, to=20, variable=rate_var, orient="horizontal", length=220).pack(anchor="w")
    readout = ttk.Label(opts, style="Muted.TLabel", text="idle", font=mono)
    readout.pack(anchor="w", pady=(18, 0))
    ttk.Label(opts, style="Muted.TLabel", wraplength=300, justify="left",
              text="The unit keeps the last button state until the next packet, so the tool sends "
                   "'no button' every 200 ms while idle — a lost release can never leave a key stuck.").pack(
        anchor="w", pady=(14, 0))

    # -- web controller panel (shown instead of the pad) --
    web_panel = ttk.Frame(ctl_body)
    ttk.Label(web_panel, style="Muted.TLabel", wraplength=520, justify="left",
              text=f"Newer firmware has its own controller page at {web_controller_url(HOST)}. GARW Genie opens it "
                   "in a window of its own, so the buttons always match what the firmware offers. The built-in pad "
                   "stays off meanwhile, so the two never send at once.").pack(anchor="w")
    web_btns = ttk.Frame(web_panel)
    web_btns.pack(anchor="w", pady=(12, 0))
    web_open_btn = ttk.Button(web_btns, text="Open web controller", style="Accent.TButton")
    web_open_btn.pack(side="left")
    web_browser_btn = ttk.Button(web_btns, text="Open in browser")
    web_browser_btn.pack(side="left", padx=(8, 0))
    web_check_btn = ttk.Button(web_btns, text="Check again")
    web_check_btn.pack(side="left", padx=(8, 0))
    web_status = ttk.Label(web_panel, style="Muted.TLabel", wraplength=520, justify="left", text="")
    web_status.pack(anchor="w", pady=(10, 0))
    web_state = {"proc": None, "probing": False}

    def web_probe():
        if web_state["probing"]:
            return
        web_state["probing"] = True
        web_status.configure(text=f"Looking for the web controller at {web_controller_url(HOST)} …")

        def work():
            title = probe_web_controller(HOST)
            web_state["probing"] = False
            if title is None:
                txt = (f"No web controller answered at {web_controller_url(HOST)}. It needs newer firmware, and this "
                       "computer must be on the GARW Wi-Fi. On older firmware use the built-in pad.")
            else:
                txt = "Web controller found" + (f" — “{title}”." if title else ".")
            ui(web_status.configure, {"text": txt})
        threading.Thread(target=work, daemon=True).start()

    def web_open_browser():
        import webbrowser
        webbrowser.open(web_controller_url(HOST))
        log(f"Controller: opened {web_controller_url(HOST)} in the browser.")

    def web_open():
        p = web_state["proc"]
        if p is not None and p.poll() is None:
            log("Controller: the web controller window is already open.")
            return
        url = web_controller_url(HOST)
        cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) \
            + ["--web-controller", url]
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")     # independent copy (see Lap Analysis)
        extra = {}
        if platform.system() == "Windows":           # a normal first window (see the Lap Analysis launch)
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1
            extra["startupinfo"] = si
        try:
            p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **extra)
        except Exception as e:                       # noqa: BLE001
            log(f"Controller: couldn't start the web controller window ({e}) — opening the browser instead.")
            web_open_browser()
            return
        web_state["proc"] = p
        log(f"Controller: opening the web controller ({url}) …")

        def watch():
            rc = p.wait()
            if rc == WEB_CONTROLLER_NO_VIEWER:
                log("Controller: no web view on this computer (see Logs → web_controller.log) — "
                    "opening the browser instead.")
                ui(web_open_browser)
        threading.Thread(target=watch, daemon=True).start()

    web_open_btn.configure(command=web_open)
    web_browser_btn.configure(command=web_open_browser)
    web_check_btn.configure(command=web_probe)

    def apply_ctl_mode(*_):
        web = ctl_mode.get() == "web"
        for w in (ctl_desc, pad, seq, opts):
            if web:
                w.grid_remove()
            else:
                w.grid()
        if web:
            web_panel.grid(row=1, column=0, columnspan=2, sticky="nw")
        else:
            web_panel.grid_remove()
        if cfg.get("controller_mode") != ctl_mode.get():
            cfg["controller_mode"] = ctl_mode.get()
            try:
                save_config(cfg)
            except OSError:
                pass
        if nb.select() == str(tab_ctl):              # switching while the tab is showing
            on_tab_changed()
    ctl_mode.trace_add("write", apply_ctl_mode)

    _ctl_bind_wheel(ctl_canvas)
    _ctl_bind_wheel(ctl_body)

    def set_pad_visual(name: Optional[str]):
        for n, b in pad_btns.items():
            b.configure(style="PadOn.TButton" if n == name else "Pad.TButton")

    def ctl_press(name):
        if not ctl_active.get():
            ctl_active.set(True)
        job = ctl_state["release_job"].pop(name, None)
        if job:
            root.after_cancel(job)
        if ctl.held != name:
            ctl.press(name)
        set_pad_visual(name)

    def ctl_release(name):
        # Debounce: key auto-repeat on X11/Windows emits Release+Press pairs; wait a moment
        # for a follow-up press before really releasing.
        def do():
            ctl_state["release_job"].pop(name, None)
            ctl.release(name)
            set_pad_visual(None)
        job = ctl_state["release_job"].pop(name, None)
        if job:
            root.after_cancel(job)
        ctl_state["release_job"][name] = root.after(70, do)

    def ctl_tap(name):
        ctl_active.set(True)
        ctl.tap(name)

    def ctl_hold(name, seconds, then=None):
        ctl_active.set(True)
        ctl.hold(name, seconds, then)
        set_pad_visual(name)
        log(f"Controller: holding {name} for {seconds:g} s" + (f", then {then}" if then else ""))

    def ctl_cancel():
        ctl.cancel()
        set_pad_visual(None)

    for name, b in pad_btns.items():
        b.bind("<ButtonPress-1>", lambda e, n=name: (ctl_press(n), "break")[1])
        b.bind("<ButtonRelease-1>", lambda e, n=name: (ctl_release(n), "break")[1])
    s_btn.configure(command=lambda: (ctl_active.set(True), ctl.settings_sequence(), set_pad_visual("left"),
                                     log(f"Controller: GARW settings sequence (Left {SETTINGS_HOLD_S:g} s, then Right)")))
    holdl_btn.configure(command=lambda: ctl_hold("left", OS_SETTINGS_HOLD_S))
    holdr_btn.configure(command=lambda: ctl_hold("right", OS_SETTINGS_HOLD_S))
    cancel_btn.configure(command=ctl_cancel)

    KEYMAP = {"Up": "up", "Down": "down", "Left": "left", "Right": "right"}

    def keys_active() -> bool:
        if not ctl_state["active"]:
            return False
        # Ask Tk for the focus path directly: root.focus_get() raises KeyError when the focus is inside a
        # Tk-internal widget such as an open combobox's drop-down list (".!combobox.popdown.f.l"), which tkinter
        # has no Python object for. Keys typed there (or in any text field) belong to that widget, not the pad.
        try:
            path = str(root.tk.call("focus"))
        except tk.TclError:
            return False
        if not path:
            return True
        if "popdown" in path:
            return False
        try:
            w = root.nametowidget(path)
        except (KeyError, tk.TclError):
            return False
        return not isinstance(w, (tk.Text, tk.Entry, ttk.Entry, tk.Listbox, tk.Spinbox))

    def on_key_press(e):
        if not keys_active():
            return
        if e.keysym in KEYMAP:
            ctl_press(KEYMAP[e.keysym])
            return "break"
        k = e.keysym.lower()
        if k == "s":
            s_btn.invoke()
        elif k == "l":
            holdl_btn.invoke()
        elif k == "r":
            holdr_btn.invoke()
        elif k == "escape":
            ctl_cancel()
        else:
            return
        return "break"

    def on_key_release(e):
        if keys_active() and e.keysym in KEYMAP:
            ctl_release(KEYMAP[e.keysym])
            return "break"

    root.bind_all("<KeyPress>", on_key_press, add="+")
    root.bind_all("<KeyRelease>", on_key_release, add="+")

    def on_tab_changed(_e=None):
        # paint the newly selected page straight away (see repaint_tabs), and note in the file log when
        # showing a tab took noticeably long — the evidence needed if a tab is ever slow to appear
        t0 = time.perf_counter()
        name = nb.tab(nb.select(), "text") if nb.select() else ""
        repaint_tabs()

        def shown():
            ms = (time.perf_counter() - t0) * 1000
            if ms > 300:
                FILE_LOG.info("tab '%s' took %.0f ms to show", name, ms)
        root.after_idle(shown)
        shown = nb.select() == str(tab_ctl)
        active = shown and ctl_mode.get() == "pad"   # the web controller drives the unit itself
        ctl_state["active"] = active
        if shown and not active:
            ctl_active.set(False)
            ctl_cancel()
            web_probe()
        elif active:
            ctl_active.set(True)
            tab_ctl.focus_set()
        else:
            ctl_active.set(False)
            ctl_cancel()
    nb.bind("<<NotebookTabChanged>>", on_tab_changed, add="+")
    apply_ctl_mode()

    def ctl_tick():
        ctl.enabled = bool(ctl_active.get())
        ctl.mode = mode_var.get()
        ctl.rate = float(rate_var.get())
        rate_lbl.configure(text=f"Repeat rate: {ctl.rate:.0f} taps/s")
        rem = ctl.holding_for()
        if rem:
            txt = f"holding {ctl.hold_button}  {rem:4.1f} s left"
        elif ctl.held:
            txt = f"{ctl.held} ({'repeat' if ctl.mode == 'repeat' else 'hold'})"
        elif not ctl.enabled:
            txt = "controller off"
        else:
            txt = "idle · heartbeat"
        readout.configure(text=f"{txt}\nlast: {ctl_log['last'] or '—'}   packets: {ctl_log['count']}")
        if not rem and not ctl.held and ctl.hold_button is None:
            # timed hold finished: clear the pad highlight
            for n, b in pad_btns.items():
                if str(b.cget("style")) == "PadOn.TButton":
                    set_pad_visual(None)
                    break
        root.after(100, ctl_tick)
    ctl_tick()

    # ---------- a web page of the unit in its own window (same viewer as the web controller) ----------
    web_windows: Dict[str, subprocess.Popen] = {}

    def open_web_window(url: str, title: str):
        p = web_windows.get(url)
        if p is not None and p.poll() is None:
            log(f"{title}: the window is already open.")
            return
        cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) \
            + ["--web-controller", url, title]
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        extra = {}
        if platform.system() == "Windows":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1
            extra["startupinfo"] = si

        def browser():
            import webbrowser
            webbrowser.open(url)
            log(f"{title}: opened {url} in the browser.")
        try:
            p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **extra)
        except Exception as e:                       # noqa: BLE001
            log(f"{title}: couldn't open a window ({e}) — using the browser.")
            browser()
            return
        web_windows[url] = p

        def watch():
            if p.wait() == WEB_CONTROLLER_NO_VIEWER:
                ui(browser)
        threading.Thread(target=watch, daemon=True).start()

    # ---------- USB devices on the unit (GET /usbports, newer firmware) ----------
    USB_KIND_LABELS = {"tpms": "Tire receiver (TPMS)", "serial": "Serial adapter", "wifi": "Wi-Fi adapter",
                       "bluetooth": "Bluetooth", "hub": "USB hub", "camera": "Camera", "other": "Other"}

    def usb_report(reply) -> Optional[Tuple[list, list, list]]:
        """(ports, devices, warnings) from GET /usbports, or None if it isn't one. The unit nests each port's
        devices inside it ({"ports": [{"port": 0, "name": "Port 0", "otg": true, "devices": [...]}]}) and puts a
        warning on the device it concerns; a flat top-level "devices" / "warning" is read as well."""
        if not isinstance(reply, dict) or not isinstance(reply.get("ports", reply.get("devices")), list):
            return None
        ports = [pt for pt in reply.get("ports") or [] if isinstance(pt, dict)]
        devices = []
        for pt in ports:
            where = pt.get("name") or (f"Port {pt['port']}" if "port" in pt else "")
            for d in pt.get("devices") or []:
                if isinstance(d, dict):
                    devices.append(dict(d, _port=where))
        devices += [d for d in reply.get("devices") or [] if isinstance(d, dict)]
        warnings = [str(reply["warning"])] if reply.get("warning") else []
        warnings += [str(d["warning"]) for d in devices if d.get("warning")]
        return ports, devices, list(dict.fromkeys(warnings))
    usb_win = {"top": None}

    def show_usb_devices():
        """What the unit sees on its USB ports, refreshed every 2 s while the window is open — plug a cable,
        receiver or adapter in and watch it appear. A device that never shows up isn't enumerating."""
        if usb_win["top"] is not None and usb_win["top"].winfo_exists():
            usb_win["top"].deiconify()
            usb_win["top"].lift()
            return
        top = tk.Toplevel(root)
        usb_win["top"] = top
        top.title(f"{APP_NAME} — USB devices on the unit")
        top.configure(bg=P["panel"])
        top.transient(root)
        frm = ttk.Frame(top, padding=14)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        ttk.Label(frm, style="Muted.TLabel", wraplength=640, justify="left",
                  text=f"What the unit sees on its USB ports (http://{HOST}/usbports), refreshed every 2 s. Plug a "
                       "receiver, cable or adapter in and watch for it here — if it never appears, the cable or port "
                       "isn't working.").grid(row=0, column=0, sticky="w")
        ttk.Label(frm, text="Ports").grid(row=1, column=0, sticky="w", pady=(10, 2))
        ports_tv = ttk.Treeview(frm, columns=("port", "otg", "count"), show="headings", height=3, selectmode="none")
        for c, t, w in (("port", "Port", 160), ("otg", "OTG", 90), ("count", "Devices", 380)):
            ports_tv.heading(c, text=t)
            ports_tv.column(c, width=w, anchor="w", stretch=c == "count")
        ports_tv.grid(row=2, column=0, sticky="ew")
        ttk.Label(frm, text="Devices").grid(row=3, column=0, sticky="w", pady=(10, 2))
        dev_cols = (("name", "Device", 250), ("kind", "Kind", 150), ("usb", "USB ID", 90), ("where", "Port", 120),
                    ("hub", "Behind a hub", 100))
        devs_tv = ttk.Treeview(frm, columns=[c for c, _t, _w in dev_cols], show="headings", height=8, selectmode="browse")
        for c, t, w in dev_cols:
            devs_tv.heading(c, text=t)
            devs_tv.column(c, width=w, anchor="w", stretch=c == "name")
        devs_tv.tag_configure("warn", foreground=P["warn"])
        devs_tv.grid(row=4, column=0, sticky="nsew")
        frm.rowconfigure(4, weight=1)
        warn_lbl = ttk.Label(frm, style="Warn.TLabel", wraplength=640, justify="left", text="")
        warn_lbl.grid(row=5, column=0, sticky="w", pady=(8, 0))
        status_lbl = ttk.Label(frm, style="Muted.TLabel", text="Reading …")
        status_lbl.grid(row=6, column=0, sticky="w", pady=(6, 0))
        btns = ttk.Frame(frm)
        btns.grid(row=7, column=0, sticky="ew", pady=(10, 0))
        live = tk.BooleanVar(value=True)
        ttk.Checkbutton(btns, text="Refresh every 2 s", variable=live).pack(side="left")
        ttk.Button(btns, text="Close", command=top.destroy).pack(side="right")
        ttk.Button(btns, text="Open in web view",
                   command=lambda: open_web_window(f"http://{HOST}/usbports", "GARW USB devices")).pack(side="right", padx=(0, 6))
        ttk.Button(btns, text="Refresh now", command=lambda: poll(force=True)).pack(side="right", padx=(0, 6))
        state_ = {"busy": False, "last": None}

        def show(reply, status):
            if not top.winfo_exists():
                return
            stamp = datetime.now().strftime("%H:%M:%S")
            if status == 404:
                status_lbl.configure(text=f"This firmware has no USB report (GET /usbports needs newer firmware). {stamp}")
                return
            report = usb_report(reply)
            if report is None:
                status_lbl.configure(text=(f"No answer from the unit at {HOST} — is this computer on the GARW Wi-Fi? {stamp}"
                                           if status in (0, None) else
                                           f"The unit's USB report wasn't readable (HTTP {status}). {stamp}"))
                return
            ports, devices, warnings = report
            if (ports, devices) != state_["last"]:
                state_["last"] = (ports, devices)
                ports_tv.delete(*ports_tv.get_children())
                for pt in ports:
                    otg = pt.get("otg")
                    own = [d for d in devices if d.get("_port") == (pt.get("name") or f"Port {pt.get('port')}")]
                    ports_tv.insert("", "end", values=(
                        pt.get("name") or f"Port {pt.get('port', '?')}",
                        "yes" if otg is True else "" if otg in (False, None) else str(otg),
                        ", ".join(str(d.get("name") or d.get("usbId") or "?") for d in own) or "—"))
                devs_tv.delete(*devs_tv.get_children())
                for d in devices:
                    kind = str(d.get("kind") or "other")
                    where = " · ".join(str(x) for x in (d.get("_port"), d.get("id")) if x)
                    devs_tv.insert("", "end", tags=("warn",) if d.get("warning") else (),
                                   values=(d.get("name") or "(no name)", USB_KIND_LABELS.get(kind, kind),
                                           d.get("usbId", ""), where, "yes" if d.get("behindHub") else ""))
                warn_lbl.configure(text="\n".join("⚠ " + w for w in warnings))
            n = len(devices)
            status_lbl.configure(text=f"{n} device{'s' if n != 1 else ''} on the unit's USB ports · read {stamp}")

        def poll(force=False):
            if not top.winfo_exists():
                return
            if not state_["busy"] and (force or live.get() or state_["last"] is None):
                state_["busy"] = True

                def work():
                    status, data = vehicle_request(HOST, "GET", "/usbports", timeout=4)
                    try:
                        reply = json.loads(data.decode("utf-8", errors="replace")) if status == 200 else None
                    except ValueError:
                        reply = None
                    state_["busy"] = False
                    ui(show, reply, status)
                threading.Thread(target=work, daemon=True).start()
            if not force:
                top.after(2000, poll)
        poll()

    # ---------- Tab: Lap Timer (GPS MAC + track database editor) ----------
    page_lap, tab_lap = tab_lap, scroll_page(tab_lap)
    LOCAL_USER_TRACKS = CONFIG_DIR / "UserTracks.txt"
    lap = {"db": _lt.UserTrackDB() if _lt else None, "lib": _lt.TrackLibrary() if _lt else None,
           "path": str(LOCAL_USER_TRACKS), "server": None, "present": None,
           # admin track editing: a Tracks.txt (full library) next to TrackList.txt takes over the library rows
           "admin": None, "admin_path": None, "admin_server": None, "admin_backed_up": False, "tl_backed_up": False,
           # what the device holds, from the last read (None = not read yet; "missing" = no file on the unit)
           "device_db": None, "device_tracks": None, "mac_device": None}

    # -- GPS --
    mac_box = ttk.LabelFrame(tab_lap, text="  GPS  ", padding=(10, 2, 10, 6))
    mac_box.grid(row=0, column=0, columnspan=2, sticky="ew")
    ttk.Label(mac_box, style="Muted.TLabel", wraplength=1150, justify="left",
              text=f"Bluetooth MAC of your GPS (on its label / in its app) and its type, kept on the device in {_lt.GPS_MAC_FILE if _lt else ''}; "
                   "the dash re-reads it whenever a dash loads. Type: pick one or type a name (letters, digits, . _ -, up to 32).").grid(row=0, column=0, sticky="w")
    # one row of controls packed left to right (a grid here would spread them under the long help line)
    mac_row = ttk.Frame(mac_box)
    mac_row.grid(row=1, column=0, sticky="w", pady=(6, 0))
    mac_var = tk.StringVar()
    mac_ent = ttk.Entry(mac_row, textvariable=mac_var, width=24)
    mac_ent.pack(side="left")
    mac_off_var = tk.BooleanVar(value=False)

    # GPS type: written as 'type=…' on the line after the address; the dash treats a file without it as racebox
    gps_type_fr = ttk.Frame(mac_row)
    gps_type_fr.pack(side="left", padx=(12, 0))
    ttk.Label(gps_type_fr, text="Type").pack(side="left")
    gps_type_var = tk.StringVar(value=_lt.DEFAULT_GPS_TYPE if _lt else "racebox")
    gps_type_box = ttk.Combobox(gps_type_fr, textvariable=gps_type_var, width=12,
                                values=list(_lt.GPS_TYPES) if _lt else ["racebox"])
    gps_type_box.pack(side="left", padx=(6, 0))

    def mac_off_toggle():
        mac_ent.configure(state="disabled" if mac_off_var.get() else "normal")
    mac_off_cb = ttk.Checkbutton(mac_row, text="No GPS (off)", variable=mac_off_var, command=mac_off_toggle)
    mac_off_cb.pack(side="left", padx=(12, 0))
    # the buttons and the status share one row on a wide window and move under the MAC on a narrow one
    mac_btns = ttk.Frame(mac_box)
    mac_scan_btn = ttk.Button(mac_btns, text="Scan for GPS…")
    mac_scan_btn.pack(side="left")
    mac_read_btn = ttk.Button(mac_btns, text="Read from device")
    mac_read_btn.pack(side="left", padx=(6, 0))
    mac_save_btn = ttk.Button(mac_btns, text="Save to device", style="Accent.TButton")
    mac_save_btn.pack(side="left", padx=(6, 0))
    mac_info = ttk.Label(mac_btns, style="Muted.TLabel", text="")
    mac_info.pack(side="left", padx=(12, 0))
    mac_layout = {"narrow": None}

    def mac_reflow(width: int) -> None:
        row_need = (mac_ent.winfo_reqwidth() + gps_type_fr.winfo_reqwidth() + mac_off_cb.winfo_reqwidth()
                    + mac_btns.winfo_reqwidth() + 60)          # paddings + the box's own frame
        narrow = width < row_need
        if narrow == mac_layout["narrow"]:
            return
        mac_layout["narrow"] = narrow
        mac_btns.pack_forget()
        mac_btns.grid_forget()
        if narrow:
            mac_btns.grid(row=2, column=0, sticky="w", pady=(6, 0))
        else:
            mac_btns.pack(in_=mac_row, side="left", padx=(12, 0))
    mac_reflow(10 ** 6)
    page_lap.bind("<Configure>", lambda e: mac_reflow(e.width) if e.widget is page_lap else None, add="+")
    mac_info.bind("<Configure>", lambda e: mac_reflow(page_lap.winfo_width()) if page_lap.winfo_width() > 1 else None, add="+")
    # -- USB stick --
    usb_box = ttk.LabelFrame(tab_lap, text="  Lap data  ", padding=(10, 2, 10, 6))
    usb_box.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
    ttk.Label(usb_box, style="Muted.TLabel", wraplength=900, justify="left",
              text=f"Sessions log to a USB stick ({USB_FOLDER}/{USB_SESSIONS} folder, FAT32) when one is in the GARW, otherwise to {_lt.LAPTIMER_DATA_DIR if _lt else ''}/{USB_SESSIONS}. "
                   "Download copies those files here (settings/MAC files left out); Prepare erases a removable drive and sets it up for the GARW.").grid(row=0, column=0, sticky="w")
    lapdata_btn = ttk.Button(usb_box, text="Download lap data…", style="Accent.TButton")
    lapdata_btn.grid(row=0, column=1, sticky="e", padx=(12, 0))
    usb_btn = ttk.Button(usb_box, text="Prepare USB stick…")
    usb_btn.grid(row=0, column=2, sticky="e", padx=(6, 0))
    usb_box.columnconfigure(0, weight=1)

    def do_usb_prepare():
        try:
            disks = usb_list_disks()
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't list the removable drives:\n{e}", parent=root)
            return
        dlg = tk.Toplevel(root)
        dlg.title("Prepare a USB stick for the lap timer")
        dlg.configure(bg=P["bg"])
        dlg.transient(root)
        dlg.geometry(f"+{root.winfo_rootx() + 220}+{root.winfo_rooty() + 160}")
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="Removable drives on this computer (internal disks are never shown):").grid(row=0, column=0, columnspan=3, sticky="w")
        tv = ttk.Treeview(frm, columns=("name", "size", "dev", "detail"), show="headings", height=6, selectmode="browse")
        for c, t, w in (("name", "Drive", 260), ("size", "Size", 90), ("dev", "Device", 150), ("detail", "", 170)):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="w")
        tv.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(6, 0))
        frm.columnconfigure(0, weight=1)
        state = {"disks": disks}

        def fill():
            tv.delete(*tv.get_children())
            for i, d in enumerate(state["disks"]):
                tv.insert("", "end", iid=str(i), values=(d.name, d.size_text, d.device, d.detail))
            if not state["disks"]:
                tv.insert("", "end", iid="none", values=("(no removable drive found — plug the stick in and press Refresh)", "", "", ""))
        fill()

        def refresh():
            try:
                state["disks"] = usb_list_disks()
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Couldn't list the removable drives:\n{e}", parent=dlg)
                return
            fill()
        ttk.Label(frm, style="Warn.TLabel", wraplength=640, justify="left",
                  text=f"EVERYTHING on the selected drive is erased. It becomes one FAT32 volume named {USB_LABEL} with an empty "
                       f"'{USB_FOLDER}' folder (with '{USB_SESSIONS}' inside it for the session logs). Type ERASE to confirm:").grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))
        confirm_var = tk.StringVar()
        erase_row = ttk.Frame(frm)
        erase_row.grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Label(erase_row, text="Type ERASE here:", style="Warn.TLabel").pack(side="left", padx=(0, 8))
        confirm_ent = ttk.Entry(erase_row, textvariable=confirm_var, width=9, style="Erase.TEntry", justify="center")
        confirm_ent.pack(side="left")
        confirm_ent.focus_set()
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=1, columnspan=2, sticky="e", pady=(4, 0))

        def go():
            sel = tv.selection()
            if not sel or sel[0] == "none":
                messagebox.showinfo(APP_NAME, "Select the USB stick first.", parent=dlg)
                return
            if confirm_var.get().strip().upper() != "ERASE":
                messagebox.showinfo(APP_NAME, "Type ERASE in the red box to confirm — this wipes the drive.", parent=dlg)
                confirm_ent.focus_set()
                confirm_ent.selection_range(0, "end")
                return
            disk = state["disks"][int(sel[0])]
            if not messagebox.askyesno("Erase this drive?", f"Erase {disk.name} ({disk.size_text}, {disk.device}) and set it up for the lap timer?\n\n"
                                       "This cannot be undone.", icon="warning", parent=dlg):
                return
            dlg.destroy()

            def worker():
                log("=" * 60)
                log(f"USB STICK: {disk.name} ({disk.size_text}, {disk.device})")
                mount = usb_prepare(disk, log)
                ui(lambda: messagebox.showinfo(APP_NAME, f"USB stick ready: FAT32 '{USB_LABEL}' with the {USB_FOLDER}/{USB_SESSIONS} folder.\n\n"
                                                           "It has been ejected so your computer can't add its hidden files — "
                                                           "unplug it and put it in the GARW.", parent=root))
            start(worker)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Erase & prepare", style="Danger.TButton", command=go).pack(side="right", padx=(0, 6))
        ttk.Button(btns, text="Refresh", command=refresh).pack(side="right", padx=(0, 12))
        dlg.grab_set()
    # not lap data: MAC/track/settings files, the dash's camera settings (Camera.txt), the dash's own index.* and
    # probe.* bookkeeping files, its best_<track>.txt best laps (what the live delta is timed against), dotfiles.
    # These are listed only on request, and "Remove from device" never deletes them.
    LAPDATA_KEEP = re.compile(r"(^gps_mac_address\.txt$|^racebox_mac_address\.txt$|^usertracks\.txt$|^unit_logs\.txt$|^camera\.|^index\.|^probe\.|^best_|config|settings|\.cfg$|\.ini$|\.conf$|^\.)", re.I)

    def do_lapdata_download(temp_usb: bool = False):
        """List the lap timer's data folder on the device, let the user pick, copy to a folder here."""
        def lister():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                files = dev.list_laptimer_data(temp_usb=temp_usb)
                info = dict(dev.lapdata_info)
                try:
                    gone = set(dev.remove_empty_laptimer_files(files, info.get("live") or ()))
                except Exception as e:          # tidying up is never worth failing the download over
                    log(f"Couldn't remove the empty leftover files: {e}")
                    gone = set()
                files = [f for f in files if not (f[0].startswith("dev:") and f[0][4:] in gone)]
                try:
                    info["obsolete"] = [] if temp_usb else dev.obsolete_laptimer_files(files, info.get("live") or ())
                except Exception as e:          # noqa: BLE001  (only an offer)
                    log(f"Couldn't check for files the LapTimer no longer uses: {e}")
                    info["obsolete"] = []
            if info["usb"] == "unmounted":
                log(f"Lap data: a USB stick ({info['usb_device']}) is in the GARW but not mounted — the LapTimer "
                    "dash only mounts it while its screen is showing.")
            ui(show_lapdata, files, info)
        start(lister)

    def show_lapdata(files: List[Tuple[str, int, float]], info: Optional[dict] = None):
        info = info or {"usb": "mounted", "now": 0.0}
        temp_usb = info.get("usb") == "temp"
        recording = set(info.get("live") or [])        # changed while the list was read (the GARW has no clock)
        dlg = tk.Toplevel(root)
        dlg.title("Lap data on the GARW")
        dlg.configure(bg=P["bg"])
        dlg.transient(root)
        dlg.geometry(f"+{root.winfo_rootx() + 160}+{root.winfo_rooty() + 120}")
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        # 0-byte files are normal: when the dash moves a log or summary it empties the old copy (it can't
        # delete files). Those in the unit's own folder were removed while listing (remove_empty_laptimer_files);
        # any left (on the stick, still open, other names) are hidden with the dash's own files and never deleted here.
        empty = {f[0] for f in files if f[1] == 0}
        split_id = IC7Device.lapdata_split
        stick = lambda i: split_id(i)[0] in IC7Device.USB_SRCS
        data_files = [f for f in files if not LAPDATA_KEEP.search(split_id(f[0])[1].rsplit("/", 1)[-1]) and f[0] not in empty]
        on_usb = any(stick(f[0]) for f in files)
        other = [f for f in files if f not in data_files]
        show_other = tk.BooleanVar(value=False)
        top = ttk.Frame(frm)
        top.grid(row=0, column=0, columnspan=4, sticky="ew")
        head = ttk.Label(top, wraplength=640, justify="left")
        head.pack(anchor="w")
        if info.get("usb") == "unmounted":
            # the dash only mounts its stick while the LapTimer screen shows — say so, and offer to read it anyway
            note = ttk.Frame(top)
            note.pack(anchor="w", fill="x", pady=(10, 2))
            ttk.Label(note, style="Warn.TLabel", wraplength=640, justify="left",
                      text=f"A USB stick is plugged into the GARW, but it isn't mounted, so its laps aren't listed. "
                           "The LapTimer dash only mounts the stick while its screen is showing — switch the dash to "
                           "the LapTimer screen and press Refresh, or read it from here (mounted read-only just for "
                           "the listing and the download, then unmounted again; nothing on it is changed).").pack(anchor="w")
            nrow = ttk.Frame(note)
            nrow.pack(anchor="w", pady=(6, 0))

            def read_stick():
                dlg.destroy()
                do_lapdata_download(temp_usb=True)

            def refresh_list():
                dlg.destroy()
                do_lapdata_download(temp_usb=False)
            ttk.Button(nrow, text="Read the USB stick from here", style="Accent.TButton", command=read_stick).pack(side="left")
            ttk.Button(nrow, text="Refresh", command=refresh_list).pack(side="left", padx=(6, 0))
        tv = ttk.Treeview(frm, columns=("sel", "where", "path", "size", "date"), show="headings", height=min(18, max(6, len(data_files))), selectmode="none")
        for c, t, w, an in (("sel", "", 36, "center"), ("where", "Location", 90, "w"), ("path", "File", 380, "w"), ("size", "Size", 90, "e"), ("date", "Modified", 150, "w")):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor=an, stretch=(c == "path"))
        tv.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
        sb = ttk.Scrollbar(frm, command=tv.yview)
        sb.grid(row=1, column=3, sticky="ns", pady=(8, 0))
        tv.configure(yscrollcommand=sb.set)
        frm.rowconfigure(1, weight=1)
        frm.columnconfigure(0, weight=1)
        tv.tag_configure("data", foreground=P["text"])
        tv.tag_configure("other", foreground=P["muted"])
        checked: Dict[str, bool] = {f[0]: True for f in data_files}

        def fill():
            """Lap files only; settings/MAC/index/probe files appear (greyed, unticked) when asked for, and
            are unticked again when hidden so a hidden file is never downloaded."""
            tv.delete(*tv.get_children())
            if not show_other.get():
                for f in other:
                    checked.pop(f[0], None)
            shown = data_files + (other if show_other.get() else [])
            shown.sort(key=lambda f: (split_id(f[0])[1].lower(), f[0]))
            for rel, size, mtime in shown:
                is_data = rel in {f[0] for f in data_files}
                checked.setdefault(rel, False)
                tv.insert("", "end", iid=rel, values=("☑" if checked[rel] else "☐", "USB stick" if stick(rel) else "Device", split_id(rel)[1],
                                                       f"{size / 1024:.0f} KB" if size >= 1024 else f"{size} B",
                                                       "● recording now" if rel in recording else
                                                       # no RTC on the GARW: a file stamped before 2015 has a
                                                       # boot-time clock, not a real date
                                                       datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
                                                       if mtime > 1420070400 else "—"),
                          tags=("data",) if is_data else ("other",))
            if not shown:
                tv.insert("", "end", iid="none", values=("", "", "(no lap files on the device)", "", ""))
            hidden = 0 if show_other.get() else len(other)
            head.configure(text=f"{len(data_files)} lap file(s) ({sum(f[1] for f in data_files) / 1e6:.1f} MB)"
                                + (" on the device and the USB stick in the GARW" if on_usb else " on the device")
                                + (" (stick read from here, read-only)" if temp_usb else "")
                                + (f" — {hidden} other file(s) hidden." if hidden else ".") + "  Click a row to tick/untick it."
                                + ("\n● recording now: the lap timer is writing it — it's copied as it is at the moment "
                                   "of download (the rest arrives if you download it again after the session), and it "
                                   "is never removed from the device." if recording else ""))

        def toggle(e):
            iid = tv.identify_row(e.y)
            if not iid or iid == "none":
                return
            checked[iid] = not checked[iid]
            tv.set(iid, "sel", "☑" if checked[iid] else "☐")
        tv.bind("<Button-1>", toggle)

        def set_all(val: bool):
            for rel in tv.get_children():
                if rel != "none":
                    checked[rel] = val
                    tv.set(rel, "sel", "☑" if val else "☐")
        fill()
        row = ttk.Frame(frm)
        row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        ttk.Button(row, text="Tick all", command=lambda: set_all(True)).pack(side="left")
        ttk.Button(row, text="Untick all", command=lambda: set_all(False)).pack(side="left", padx=(6, 0))
        if other:
            ttk.Checkbutton(row, text=f"Show other files ({len(other)})", variable=show_other, command=fill).pack(side="left", padx=(18, 0))
        obsolete = [i for i in (info.get("obsolete") or []) if not temp_usb]
        if obsolete:
            def tidy():
                where = lambda i: "USB stick" if stick(i) else "device"   # noqa: E731
                listing = "\n".join(f"  {split_id(i)[1]}  ({where(i)})" for i in obsolete[:14]) + \
                    ("\n  …" if len(obsolete) > 14 else "")
                if not messagebox.askyesno(
                        "Remove old LapTimer files?",
                        f"The LapTimer on this GARW (3.24 or later) no longer writes or reads these {len(obsolete)} "
                        f"file(s) — its session counter is now sessionNo= in laptimer_config.txt, the lap results "
                        f"are in the logs, and it keeps no .bak copies:\n\n{listing}\n\nDelete them? Session logs, "
                        "summaries of older sessions and best laps are not touched.", icon="warning", parent=dlg):
                    return
                dlg.destroy()

                def worker():
                    with IC7Device(log, confirm) as dev:
                        dev.remove_laptimer_files(obsolete)
                    ui(do_lapdata_download)
                start(worker)
            ttk.Button(row, text=f"Tidy up ({len(obsolete)} old file{'s' if len(obsolete) != 1 else ''})…",
                       command=tidy).pack(side="left", padx=(18, 0))
        delete_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="Remove from device after a verified download" + (" (not from the stick: read-only)" if temp_usb else ""),
                        variable=delete_var).pack(side="left", padx=(24, 0))

        def go():
            rels = [r for r, v in checked.items() if v]
            if not rels:
                messagebox.showinfo(APP_NAME, "Nothing is ticked.", parent=dlg)
                return
            dest = filedialog.askdirectory(title="Download the lap data into which folder?", parent=dlg)
            if not dest:
                return
            delete_after = delete_var.get()
            if delete_after and not messagebox.askyesno("Remove from device?", f"After each of the {len(rels)} file(s) is downloaded and its size "
                                                          "verified, delete it from the device?\n\nThe lap timer won't see those sessions any more. Its own files "
                                                          "(best_<track>.txt best laps, settings, MAC) always stay on the device.",
                                                          icon="warning", parent=dlg):
                return
            dlg.destroy()

            def worker():
                if not gui_preflight():
                    raise RuntimeError(f"GARW device not reachable at {HOST}.")
                log("=" * 60)
                log(f"LAP DATA: {len(rels)} file(s) from the GARW → {dest}" + ("  (removing from device)" if delete_after else ""))
                with IC7Device(log, confirm, set_progress) as dev:
                    dev.require_laptimer(need_data_dir=False)
                    n = dev.download_laptimer_data(rels, dest, delete_after, temp_usb=temp_usb,
                                                   never_delete=lambda r: bool(LAPDATA_KEEP.search(r.rsplit("/", 1)[-1]))
                                                   or any(split_id(e)[1] == r for e in empty))
                    live = list(getattr(dev, "lapdata_live", []))
                log(f"Done — {n} file(s) in {dest}")
                cfg["lapdata_dir"] = dest
                save_config(cfg)
                extra = ("\n\nand the sessions removed from the device (the dash's own files — best laps, settings, empty copies — kept)."
                         if delete_after else "")
                if live:
                    extra += ("\n\nStill being recorded (copied as it was when its download started, and left on the "
                              "device):\n  " + "\n  ".join(live[:6]) + ("\n  …" if len(live) > 6 else ""))
                ui(lambda: messagebox.showinfo(APP_NAME, f"{n} file(s) downloaded to\n{dest}" + extra, parent=root))
            start(worker)
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=4, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Download to folder…", style="Accent.TButton", command=go).pack(side="right", padx=(0, 6))
        dlg.grab_set()
    lapdata_btn.configure(command=do_lapdata_download)
    usb_btn.configure(command=do_usb_prepare)

    lap_presence = ttk.Label(usb_box, style="Muted.TLabel", wraplength=1150, justify="left",
                             text=f"LapTimer dash on device: (not checked — connect to the GARW device)")
    lap_presence.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def lap_refresh_presence(dev: IC7Device):
        """Called on every device refresh: is the LapTimer add-on installed?"""
        present = dev._remote_exists(_lt.LAPTIMER_FILE)
        data_dir = present and dev._remote_exists(_lt.LAPTIMER_DATA_DIR)
        lap["present"], lap["data_dir"] = present, data_dir
        txt = ((f"LapTimer dash on device: ✓ installed ({_lt.LAPTIMER_FILE}); data folder {_lt.LAPTIMER_DATA_DIR} "
                + ("✓ present" if data_dir else "✗ missing — open the LapTimer screen on the GARW once to create it "
                   "(Device Dashes → Active screens… if it isn't on the dash)")) if present else
               f"LapTimer dash on device: ✗ not installed — {_lt.LAPTIMER_FILE} is missing. Install it first: Device "
               "Dashes → Install from .zip/.enc… → LapTimer.enc, then open the LapTimer screen on the GARW once. Until "
               "then the GPS and track buttons that touch the device will refuse. Local track editing still works.")
        ui(lap_presence.configure, {"text": txt, "style": "Ok.TLabel" if (present and data_dir) else "Warn.TLabel"})
        if present and data_dir:
            lap_read_device(dev)

    def lap_ready(what: str) -> bool:
        """Before a GPS or track action on the device: when the last check found the LapTimer missing (or not
        yet run), say so in a box straight away — with the steps — instead of failing after connecting.
        Unknown (not checked yet) carries on; the action's own check on the device still applies."""
        if lap.get("present") is False:
            if messagebox.askyesno(
                    "LapTimer isn't installed",
                    f"The LapTimer dash isn't on this GARW, so {what} has nowhere to go yet.\n\n"
                    "To set it up:\n"
                    "  1. Install LapTimer.enc (Device Dashes → Install from .zip/.enc…).\n"
                    "  2. Make it an active screen (Device Dashes → Active screens…).\n"
                    "  3. Open the LapTimer screen on the GARW once — that creates its data folder.\n"
                    "  4. Come back here and try again.\n\n"
                    "Install LapTimer.enc now?", parent=root):
                path = filedialog.askopenfilename(title="Select LapTimer.enc", parent=root,
                                                  filetypes=[("Encrypted add-ons", "*.enc"), ("All files", "*.*")])
                if path:
                    install_zip(path)            # takes .enc too
            return False
        if lap.get("present") and lap.get("data_dir") is False:
            messagebox.showinfo(
                "Open the LapTimer once",
                f"The LapTimer dash is installed but hasn't run yet, so its data folder ({_lt.LAPTIMER_DATA_DIR}) "
                f"doesn't exist and {what} has nowhere to go.\n\n"
                "Open the LapTimer screen on the GARW once (make it an active screen under Device Dashes → "
                "Active screens… if it isn't on the dash), then press Refresh on Device Dashes and try again.\n\n"
                "(GARW Genie never creates that folder itself.)", parent=root)
            return False
        return True

    def lap_read_device(dev: IC7Device):
        """Read the GPS MAC and UserTracks.txt from the unit (read only — nothing is created here) and show
        them: the MAC fills in, and the tracks table marks which custom tracks the unit has."""
        mac_path, mac, _old = read_gps_mac(dev)
        trk = dev.read_text_file(_lt.USER_TRACKS_FILE)
        value = _lt.gps_mac_parse(mac)[0] if mac is not None else None
        gtype = _lt.gps_type_parse(mac)
        lap["device_tracks"] = "missing" if trk is None else _lt.UserTrackDB.parse(trk)

        def show():
            # fill the MAC in unless the user has typed something of their own since the last read
            cur = "off" if mac_off_var.get() else mac_normalise(mac_var.get() or "") or (mac_var.get().strip() or None)
            if mac is not None and (cur in (None, lap["mac_device"])):
                mac_off_var.set(value == "off")
                mac_off_toggle()
                mac_var.set("" if value in (None, "off") else value)
                gps_type_var.set(gtype)
            lap["mac_device"] = value if mac is not None else None
            mac_info.configure(text=mac_status_text(value, gtype, mac_path)
                               if mac is not None else f"On device: no {os.path.basename(_lt.GPS_MAC_FILE)} yet")
            fill_trk_tree()
        ui(show)
        n = 0 if trk is None else len(lap["device_tracks"].tracks)
        log(f"Lap timer on device: GPS {'not set' if mac is None else (value or 'default')}"
            + (f" ({gtype})" if mac is not None else "") + ", "
            + (f"no {os.path.basename(_lt.USER_TRACKS_FILE)}" if trk is None else f"{n} custom track(s) in {os.path.basename(_lt.USER_TRACKS_FILE)}"))

    def do_lap_refresh():
        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                lap_refresh_presence(dev)
                if not lap.get("present"):
                    log("LapTimer isn't installed on the device — nothing to read.")
        start(worker)

    def mac_status_text(value: Optional[str], gtype: str, path: Optional[str]) -> str:
        """'On device: D4:F7:… (racebox)' — plus the older file's name when the setting came from it."""
        txt = "On device: " + ("GPS off" if value == "off" else value or "— no MAC (default used)")
        if value and value != "off":
            txt += f"  ({gtype})"
        if path and path != _lt.GPS_MAC_FILE:
            txt += f"  (older {os.path.basename(path)})"
        return txt

    def read_gps_mac(dev: IC7Device) -> Tuple[Optional[str], Optional[bytes], Optional[bytes]]:
        """-> (path, data, legacy_data): the MAC file the dash uses — GPS_MAC_Address.txt, or the older
        Racebox_MAC_Address.txt when only that one is there — and the older file's contents (None if absent)."""
        data = dev.read_text_file(_lt.GPS_MAC_FILE)
        legacy = dev.read_text_file(_lt.LEGACY_MAC_FILE)
        if data is not None:
            if legacy is not None and (_lt.gps_mac_parse(legacy)[0], _lt.gps_type_parse(legacy)) != \
                    (_lt.gps_mac_parse(data)[0], _lt.gps_type_parse(data)):
                log(f"Note: {os.path.basename(_lt.LEGACY_MAC_FILE)} (read by older dashes) holds "
                    f"{_lt.gps_mac_parse(legacy)[0] or 'no MAC'}; {os.path.basename(_lt.GPS_MAC_FILE)} is used.")
            return _lt.GPS_MAC_FILE, data, legacy
        if legacy is not None:
            return _lt.LEGACY_MAC_FILE, legacy, legacy
        return None, None, None

    def retire_legacy_mac(dev: IC7Device, value: Optional[str]) -> None:
        """Delete the older Racebox_MAC_Address.txt once GPS_MAC_Address.txt holds the setting (a MAC or 'off'):
        GPS_MAC_Address.txt is read back first and must say `value`. A failure is logged, never fatal — the
        new file is already in place."""
        old = _lt.LEGACY_MAC_FILE
        if not value or dev.read_text_file(old) is None:
            return
        now = dev.read_text_file(_lt.GPS_MAC_FILE)
        if now is None or _lt.gps_mac_parse(now)[0] != value:
            log(f"Kept {os.path.basename(old)}: {os.path.basename(_lt.GPS_MAC_FILE)} didn't read back as {value}.")
            return
        rc, _, err = dev._run(f"rm -f {_sq(old)} && sync")
        if rc != 0 or dev.read_text_file(old) is not None:
            log(f"WARNING: couldn't delete {old}: {err.strip() or 'still present'}")
            return
        log(f"Deleted {old} — {os.path.basename(_lt.GPS_MAC_FILE)} now holds the setting ({value}).")

    def mac_normalise(v: str) -> Optional[str]:
        v = v.strip().upper().replace("-", ":")
        if _lt and _lt.MAC_RE.match(v):
            return v
        if re.fullmatch(r"[0-9A-F]{12}", v):
            return ":".join(v[i:i + 2] for i in range(0, 12, 2))
        return None

    def do_mac_read():
        if not lap_ready("the GPS setting"):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.require_laptimer()
                path, data, _old = read_gps_mac(dev)
                if data is None:
                    # Not there yet: create it with the default ('off') so the device always has one.
                    log(f"{_lt.GPS_MAC_FILE} is not on the device — creating it with the default 'off'.")
                    path, data = _lt.GPS_MAC_FILE, _lt.gps_mac_render("off", None, _lt.DEFAULT_GPS_TYPE)
                    dev.write_text_file(_lt.GPS_MAC_FILE, data, "GPS setting")
                elif path != _lt.GPS_MAC_FILE:
                    # Only the older Racebox_MAC_Address.txt is there: carry its value over to the new file
                    # (fresh comment lines) so a current dash reads the same setting. The old file stays as it is.
                    old_value = _lt.gps_mac_parse(data)[0]
                    if old_value:
                        log(f"{_lt.GPS_MAC_FILE} is not on the device — creating it from "
                            f"{os.path.basename(_lt.LEGACY_MAC_FILE)} ({old_value}).")
                        data = _lt.gps_mac_render(old_value, None, _lt.gps_type_parse(data))
                        dev.write_text_file(_lt.GPS_MAC_FILE, data, "GPS setting")
                        path = _lt.GPS_MAC_FILE
                    else:
                        log(f"{os.path.basename(_lt.LEGACY_MAC_FILE)} has no MAC and no 'off' — "
                            f"{os.path.basename(_lt.GPS_MAC_FILE)} not created (the dash uses its default).")
                if path == _lt.GPS_MAC_FILE:
                    retire_legacy_mac(dev, _lt.gps_mac_parse(data)[0])
            value, status = _lt.gps_mac_parse(data)
            gtype = _lt.gps_type_parse(data)

            def show():
                mac_off_var.set(value == "off")
                mac_off_toggle()
                mac_var.set("" if value in (None, "off") else value)
                gps_type_var.set(gtype)
                mac_info.configure(text=mac_status_text(value, gtype, path))
                lap["mac_device"] = value
            ui(show)
            log(f"GPS file on device ({os.path.basename(path)}): {status}"
                + (f" — {value}" if value and value != "off" else "") + f", type {gtype}")
        start(worker)

    def do_mac_save():
        if mac_off_var.get():
            value = "off"
        else:
            value = mac_normalise(mac_var.get())
            if not value:
                messagebox.showerror(APP_NAME, "That isn't a Bluetooth MAC address.\nExpected six pairs of hex digits, e.g. D4:F7:FA:9E:08:97 "
                                               "(dashes and lower case are fine) — or tick 'No GPS (off)'.", parent=root)
                return
            mac_var.set(value)
        gtype = _lt.gps_type_normalise(gps_type_var.get()) if _lt else None
        if not gtype:
            messagebox.showerror(APP_NAME, "That isn't a valid GPS type.\nUse letters, digits, '.', '_' and '-' only, "
                                           "up to 32 characters — e.g. racebox or generic.", parent=root)
            return
        gps_type_var.set(gtype)
        if not lap_ready("the GPS setting"):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.require_laptimer()
                existing = dev.read_text_file(_lt.GPS_MAC_FILE)       # keep the file's comment lines
                dev.write_text_file(_lt.GPS_MAC_FILE, _lt.gps_mac_render(value, existing, gtype), "GPS setting")
                retire_legacy_mac(dev, value)                          # the old Racebox_MAC_Address.txt goes
                ui(mac_info.configure, {"text": mac_status_text(value, gtype, _lt.GPS_MAC_FILE)})
                lap["mac_device"] = value
            # the dash re-reads the file whenever a dash loads — a screen flip is enough, no restart needed
            reload_dash_settings()
            log("Done." + ("" if value == "off" else " A different MAC connects right away; the same MAC reconnects on the next power cycle."))
        start(worker)
    def show_scan_results(devs: List[Tuple[str, str, Optional[int], bool]]):
        """Pick a device from the scan. GPS units first; everything else behind a checkbox."""
        rb = [d for d in devs if _is_gps(d[1])]
        dlg = tk.Toplevel(root)
        dlg.title("Bluetooth devices near this computer")
        dlg.configure(bg=P["bg"])
        dlg.transient(root)
        dlg.geometry(f"+{root.winfo_rootx() + 220}+{root.winfo_rooty() + 160}")
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        head = (f"{len(rb)} GPS device(s) found." if rb else
                "No GPS found. A GPS stops advertising while anything is connected to it. The usual culprit is the GARW "
                "itself: switched on with this GPS's MAC set, the lap timer grabs it within seconds. Switch the GARW off "
                "(or save 'No GPS' to it), close the GPS's phone app, then scan again.")
        if rb and not all(d[3] for d in rb):
            head += ("\n\nmacOS hides Bluetooth MAC addresses from apps and none of the workarounds got it for this GPS, "
                     "so only a UUID is known — the log shows what was tried. Read the MAC off the GPS's label / its app, "
                     "or scan from a Windows or Linux machine.")
        ttk.Label(frm, text=head, wraplength=560, justify="left").grid(row=0, column=0, columnspan=2, sticky="w")
        show_all = tk.BooleanVar(value=not rb)
        cols = ("name", "mac", "rssi")
        tv = ttk.Treeview(frm, columns=cols, show="headings", height=min(12, max(4, len(devs))), selectmode="browse")
        for c, t, w in (("name", "Name", 240), ("mac", "MAC address", 300), ("rssi", "Signal", 70)):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="w" if c != "rssi" else "center")
        tv.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        frm.rowconfigure(2, weight=1)
        frm.columnconfigure(0, weight=1)
        by_addr = {a: (n, real) for a, n, _, real in devs}

        def fill(*_):
            tv.delete(*tv.get_children())
            for addr, name, rssi, real in (devs if show_all.get() else rb):
                tv.insert("", "end", iid=addr, values=(name or "(no name)", addr if real else f"{addr}  (UUID — MAC hidden by macOS)",
                                                       f"{rssi} dBm" if rssi is not None else "—"),
                          tags=("rb",) if _is_gps(name) and real else ("uuid",) if not real else ())
            tv.tag_configure("rb", foreground=P["ok"])
            tv.tag_configure("uuid", foreground=P["muted"])
            kids = tv.get_children()
            if kids:
                tv.selection_set(kids[0])
        ttk.Checkbutton(frm, text=f"Show all {len(devs)} device(s) seen", variable=show_all, command=fill).grid(row=1, column=0, sticky="w", pady=(8, 0))
        fill()
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def use():
            sel = tv.selection()
            if not sel:
                return
            name, real = by_addr.get(sel[0], ("", False))
            if not real:
                messagebox.showinfo(APP_NAME, "That's a macOS UUID, not a MAC address — the dash needs the real MAC "
                                              "(printed on the GPS's label and shown in its phone app).", parent=dlg)
                return
            mac_off_var.set(False)
            mac_off_toggle()
            mac_var.set(sel[0])
            t = _lt.gps_type_for_name(name) if _lt else None
            if t:
                gps_type_var.set(t)
            log(f"GPS selected from scan: {name} {sel[0]} — press 'Save to device' to store it.")
            dlg.destroy()
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Use selected MAC", style="Accent.TButton", command=use).pack(side="right", padx=(0, 6))
        tv.bind("<Double-1>", lambda e: use())
        dlg.grab_set()

    def do_mac_scan():
        def worker():
            log("=" * 60)
            log("BLUETOOTH SCAN from this computer (bleak)")
            devs = ble_scan(12, log)
            for addr, name, rssi, real in devs:
                if _is_gps(name):
                    log(f"  GPS: {name}  {addr}" + ("" if real else " (UUID)") + (f"  ({rssi} dBm)" if rssi is not None else ""))
            ui(show_scan_results, devs)
        start(worker)
    mac_scan_btn.configure(command=do_mac_scan)
    mac_read_btn.configure(command=do_mac_read)
    mac_save_btn.configure(command=do_mac_save)

    # -- Tracks: GARW library (read-only TrackList.txt) + the user's UserTracks.txt --
    trk_box = ttk.LabelFrame(tab_lap, text="  Tracks  ", padding=(10, 2, 10, 6))
    trk_box.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
    tab_lap.rowconfigure(1, weight=1)
    tab_lap.columnconfigure(0, weight=1)
    trow0 = ttk.Frame(trk_box)
    trow0.grid(row=0, column=0, columnspan=3, sticky="ew")
    trk_file_lbl = ttk.Label(trow0, style="Muted.TLabel", text="")
    trk_file_lbl.pack(side="left")
    ttk.Label(trow0, text="   Search:", style="Muted.TLabel").pack(side="left", padx=(12, 4))
    trk_q = tk.StringVar()
    trk_q_ent = ttk.Entry(trow0, textvariable=trk_q, width=22)
    trk_q_ent.pack(side="left")
    trk_show_lib = tk.BooleanVar(value=True)
    ttk.Checkbutton(trow0, text="Show GARW library", variable=trk_show_lib, command=lambda: fill_trk_tree()).pack(side="left", padx=(12, 0))
    tcols = ("name", "source", "device", "type", "region", "country", "sf", "sectors", "radius")
    trk_tree = ttk.Treeview(trk_box, columns=tcols, show="headings", selectmode="extended", height=10)
    for c, txt, w in (("name", "Track", 240), ("source", "Source", 150), ("device", "On device", 110), ("type", "Type", 120), ("region", "Region", 130),
                      ("country", "Country", 140), ("sf", "Start", 170), ("sectors", "Sectors", 60), ("radius", "Radius m", 70)):
        trk_tree.heading(c, text=txt)
        trk_tree.column(c, width=w, anchor="w" if c in ("name", "region", "country", "source", "device") else "center", stretch=(c == "name"))
    trk_tree.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
    trk_sb = ttk.Scrollbar(trk_box, command=trk_tree.yview)
    trk_sb.grid(row=1, column=2, sticky="ns", pady=(4, 0))
    trk_tree.configure(yscrollcommand=trk_sb.set)
    trk_box.rowconfigure(1, weight=1, minsize=120)   # the table never collapses when the window is short
    trk_box.columnconfigure(0, weight=1)
    trow = ttk.Frame(trk_box)
    trow.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
    trk_new_btn = ttk.Button(trow, text="New track…", style="Accent.TButton")
    trk_new_btn.pack(side="left")
    trk_edit_btn = ttk.Button(trow, text="Edit on map…")
    trk_edit_btn.pack(side="left", padx=(6, 0))
    trk_dup_btn = ttk.Button(trow, text="Duplicate")
    trk_dup_btn.pack(side="left", padx=(6, 0))
    trk_del_btn = ttk.Button(trow, text="Delete", style="Danger.TButton")
    trk_del_btn.pack(side="left", padx=(6, 0))
    trk_gmaps_btn = ttk.Button(trow, text="Google Maps")
    trk_gmaps_btn.pack(side="left", padx=(18, 0))
    trk_upload_btn = ttk.Button(trow, text="Upload UserTracks.txt to device", style="Accent.TButton")
    trk_upload_btn.pack(side="right")
    trk_download_btn = ttk.Button(trow, text="Download from device")
    trk_download_btn.pack(side="right", padx=(0, 6))
    trk_refresh_btn = ttk.Button(trow, text="Refresh from device")
    trk_refresh_btn.pack(side="right", padx=(0, 6))
    # On a narrow window the device buttons drop to a second row instead of being squeezed off the end.
    trow2 = ttk.Frame(trow)          # inside trow, so its buttons may be packed into it
    trk_dev_btns = (trk_upload_btn, trk_download_btn, trk_refresh_btn)
    trk_left_btns = (trk_new_btn, trk_edit_btn, trk_dup_btn, trk_del_btn, trk_gmaps_btn)
    trow_state = {"split": False}

    def trk_rows_fit(_e=None):
        try:
            avail = trk_box.winfo_width() - 4
            if avail <= 1:
                return
            left = sum(b.winfo_reqwidth() for b in trk_left_btns) + 6 * 3 + 18
            right = sum(b.winfo_reqwidth() for b in trk_dev_btns) + 12
            need = left + 12 + right
            if not trow_state["split"] and avail < need:
                for b in trk_dev_btns:
                    b.pack_forget()
                for b, pad in zip(trk_dev_btns, ((0, 0), (0, 6), (0, 6))):
                    b.pack(in_=trow2, side="right", padx=pad)
                # first in the packing order: it takes a full-width strip along the bottom of the row
                trow2.pack(side="bottom", fill="x", pady=(6, 0), before=trk_new_btn)
                trow_state["split"] = True
            elif trow_state["split"] and avail >= need + 24:
                trow2.pack_forget()
                for b in trk_dev_btns:
                    b.pack_forget()
                for b, pad in zip(trk_dev_btns, ((0, 0), (0, 6), (0, 6))):
                    b.pack(in_=trow, side="right", padx=pad)
                trow_state["split"] = False
        except tk.TclError:
            pass
    trk_box.bind("<Configure>", trk_rows_fit, add="+")
    # packed ahead of the file name (before=…), so on a narrow window the long path gets clipped, not the buttons
    trk_saveas_btn = ttk.Button(trow0, text="Save copy as…")
    trk_saveas_btn.pack(side="right", before=trk_file_lbl)
    trk_open_btn = ttk.Button(trow0, text="Open file…")
    trk_open_btn.pack(side="right", padx=(0, 6), before=trk_file_lbl)
    trk_status = ttk.Label(trk_box, style="Muted.TLabel", text="")   # not shown: the hints live in the log and the file line

    # row ids: "u:<index>" = user track, "l:<name>" = library entry
    def trk_save_local():
        if not lap["db"]:
            return
        try:
            Path(lap["path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(lap["path"]).write_bytes(lap["db"].serialize())
        except OSError as e:
            log(f"ERROR: could not save {lap['path']}: {e}")

    def trk_load_library():
        for c in (app_dir() / "TrackList.txt", Path(getattr(sys, "_MEIPASS", "") or "") / "TrackList.txt",
                  Path(__file__).resolve().parent / "TrackList.txt"):
            if c.is_file():
                lap["lib"] = _lt.TrackLibrary.parse(c.read_bytes())
                log(f"GARW track library: {len(lap['lib'].entries)} tracks from {c.name}")
                return
        log("TrackList.txt not found next to the app — the GARW library list is empty (custom tracks still work).")

    def trk_load_admin():
        """Admin track editors: a Tracks.txt (the full library) beside the app / TrackList.txt makes every
        library track editable. Without it nothing changes."""
        here = Path(__file__).resolve().parent
        for d in dict.fromkeys((app_dir(), here, CONFIG_DIR)):
            for nm in ("Tracks.txt", "tracks.txt"):
                c = Path(d) / nm
                if c.is_file():
                    try:
                        lap["admin"] = _lt.parse_admin_tracks(c.read_bytes())
                    except Exception as e:
                        log(f"ERROR: {c} is not a readable track file ({e}) — admin track editing is off.")
                        return
                    lap["admin_path"] = str(c)
                    log(f"ADMIN track editing: {len(lap['admin'].tracks)} library tracks from {c} — edits save to that file.")
                    return

    def trk_save_admin():
        p = Path(lap["admin_path"])
        if not lap["admin_backed_up"]:            # one backup of the untouched file per session
            bak = CONFIG_DIR / "tracks_backups" / f"Tracks_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak.write_bytes(p.read_bytes())
            lap["admin_backed_up"] = True
            log(f"  original Tracks.txt backed up → {bak}")
        # First line on every save: '#LAPTIMER_TRACKS v1|<count>|<date>' — the date is the data version, with
        # '.2', '.3' … for further saves the same day; v1 is the line format and never changes here.
        adb = lap["admin"]
        today = datetime.now().strftime("%Y-%m-%d")
        if isinstance(adb, _lt.TrackDB):
            stamp = adb.date = _lt.next_db_date(adb.date, today)
        else:                                      # a plain-newline Tracks.txt: the header goes in as a comment
            prev = next((_lt.HEADER_RE.match(c.strip()) for c in adb.comments
                         if _lt.HEADER_RE.match(c.strip())), None)
            stamp = _lt.next_db_date((prev.group(3) or "") if prev else "", today)
            adb.comments = ([_lt.admin_header(len(adb.tracks), stamp)]
                            + [c for c in adb.comments if not c.lstrip().startswith("#LAPTIMER_TRACKS")])
        p.write_bytes(adb.serialize())
        log(f"  Tracks.txt header: {_lt.admin_header(len(adb.tracks), stamp, getattr(adb, 'version', 1))}")
        trk_sync_tracklist()

    def trk_sync_tracklist():
        """Tracks.txt is the master: after every admin change the stripped TrackList.txt beside it is rewritten
        from it (same order, name|region|cc|country|centre to 2 decimals), so added, edited, duplicated and
        deleted tracks all carry over. The untouched TrackList.txt is backed up once per session."""
        adb = lap["admin"]
        dest = Path(lap["admin_path"]).parent / "TrackList.txt"
        if dest.exists() and not lap["tl_backed_up"]:
            bak = CONFIG_DIR / "tracks_backups" / f"TrackList_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak.write_bytes(dest.read_bytes())
            log(f"  original TrackList.txt backed up → {bak}")
        lap["tl_backed_up"] = True
        dest.write_text(_lt.tracklist_text(adb), encoding="utf-8", newline="\n")
        log(f"  TrackList.txt synced ({len(adb.tracks)} tracks) → {dest}")

    def trk_load_local(path: Optional[str] = None):
        if not _lt:
            return
        p = Path(path or lap["path"])
        if p.is_file():
            try:
                lap["db"] = _lt.UserTrackDB.parse(p.read_bytes())
                lap["path"] = str(p)
                log(f"Loaded {len(lap['db'].tracks)} custom track(s) from {p}")
            except Exception as e:
                messagebox.showerror(APP_NAME, f"Couldn't read {p}:\n{e}", parent=root)
                return
        else:
            lap["db"] = _lt.UserTrackDB()      # empty, with the standard comment header on first save
            lap["path"] = str(p)
        fill_trk_tree()

    def fill_trk_tree(*_):
        db, lib = lap["db"], lap["lib"]
        trk_tree.delete(*trk_tree.get_children())
        if not db:
            return
        q = trk_q.get().strip().lower()
        user_names = {t.name for t in db.tracks}
        adb = lap["admin"]
        lib_names = {t.name for t in adb.tracks} if adb else (set(lib.by_name) if lib else set())
        rows = []

        def kind_of(t):
            return ("Point-to-point" + (f" {t.start_hdg}°" if t.start_hdg is not None else "")) if t.point_to_point else "Circuit"
        dev_t = lap.get("device_tracks")
        dev_lines = {} if not dev_t or dev_t == "missing" else {t.name: t.to_line() for t in dev_t.tracks}

        def on_device(t):
            if dev_t is None:
                return "? (refresh)"
            if t.name not in dev_lines:
                return "✗ not on device"
            return "✓ on device" if dev_lines[t.name] == t.to_line() else "≠ differs"
        if adb and trk_show_lib.get():
            for i, t in enumerate(adb.tracks):
                rows.append((f"a:{i}", t.country, t.name, (t.name, "GARW library (Tracks.txt)", "built in", kind_of(t), t.region,
                                                           f"{t.country} ({t.cc})" if t.cc else t.country, _lt.fmt_pt(t.sf),
                                                           len(t.sectors), t.radius), "admin"))
        for i, t in enumerate(db.tracks):
            kind = kind_of(t)
            src = "Custom (replaces library)" if t.name in lib_names else "Custom"
            rows.append((f"u:{i}", t.country, t.name, (t.name, src, on_device(t), kind, t.region, f"{t.country} ({t.cc})" if t.cc else t.country,
                                                       _lt.fmt_pt(t.sf), len(t.sectors), t.radius), "user"))
        if lib and trk_show_lib.get() and not adb:
            for e in lib.entries:
                if e.name in user_names:
                    continue   # the custom one replaces it on the device
                rows.append((f"l:{e.name}", e.country, e.name, (e.name, "GARW library", "built in", "—", e.region, f"{e.country} ({e.cc})" if e.cc else e.country,
                                                                 "(not editable here)", "", ""), "lib"))
        for iid, country, name, vals, tag in sorted(rows, key=lambda r: (r[4] != "user", r[1].lower(), r[2].lower())):
            if q and not any(q in str(v).lower() for v in vals[:6]):
                continue
            trk_tree.insert("", "end", iid=iid, values=vals, tags=(tag,))
        trk_tree.tag_configure("user", foreground=P["ok"])
        trk_tree.tag_configure("lib", foreground=P["muted"])
        trk_tree.tag_configure("admin", foreground=P["accent"])
        n_lib = len(lib.entries) if lib else 0
        shown = lap["path"].replace(str(Path.home()), "~")
        if adb:
            trk_file_lbl.configure(text=f"ADMIN · {len(adb.tracks)} library tracks in {lap['admin_path'].replace(str(Path.home()), '~')}"
                                        f"   ·   {len(db.tracks)} custom")
        else:
            trk_file_lbl.configure(text=f"{len(db.tracks)} custom track(s) in {shown}   ·   {n_lib} in the GARW library")
        local_names = {t.name for t in db.tracks}
        extra = sorted(n for n in dev_lines if n not in local_names)
        if dev_t == "missing":
            trk_file_lbl.configure(text=trk_file_lbl.cget("text") + "   ·   device: no UserTracks.txt yet")
        elif extra:
            trk_file_lbl.configure(text=trk_file_lbl.cget("text") + f"   ·   device also has {len(extra)} not here: "
                                   + ", ".join(extra[:4]) + ("…" if len(extra) > 4 else "") + " (Download from device)")
        if db.tracks:
            trk_status.configure(text=f"Custom tracks (green) save to {shown} as you edit; nothing reaches the device until 'Upload UserTracks.txt to device'. "
                                      "A custom track named like a library track replaces it. The map editor opens in your browser (needs internet).")
        else:
            trk_status.configure(text=f"No custom tracks yet. Grey rows are the GARW library (built in, not editable): select one and 'Edit on map…' to make "
                                      f"your own version, or 'New track…'. Custom tracks are kept in {shown} and go to the device with 'Upload UserTracks.txt to device'.")
    trk_q.trace_add("write", fill_trk_tree)

    def trk_selected() -> List[str]:
        return list(trk_tree.selection())

    def editor() -> "_lt.EditorServer":
        if lap["server"] is None:
            def on_save(index: int, t: "_lt.Track") -> int:
                db = lap["db"]
                dup = db.find(t.name)
                if index < 0:
                    if dup is not None:
                        raise ValueError(f"a custom track called '{t.name}' already exists")
                    db.tracks.append(t)
                    index = len(db.tracks) - 1
                else:
                    if dup is not None and dup != index:
                        raise ValueError(f"another custom track is already called '{t.name}'")
                    db.tracks[index] = t
                trk_save_local()
                log(f"Custom track saved: {t.name}  (start {_lt.fmt_pt(t.sf)}, {len(t.sectors)} sectors"
                    + (", point-to-point" if t.point_to_point else "") + ")")
                ui(fill_trk_tree)
                return index
            lap["server"] = _lt.EditorServer(lambda: lap["db"], on_save, library=lap["lib"])
        return lap["server"]

    def editor_admin() -> "_lt.EditorServer":
        if lap["admin_server"] is None:
            def on_save(index: int, t: "_lt.Track") -> int:
                adb = lap["admin"]
                dup = adb.find(t.name)
                if index < 0:
                    if dup is not None:
                        raise ValueError(f"Tracks.txt already has a track called '{t.name}'")
                    adb.tracks.append(t)
                    index = len(adb.tracks) - 1
                else:
                    if dup is not None and dup != index:
                        raise ValueError(f"another track in Tracks.txt is already called '{t.name}'")
                    adb.tracks[index] = t
                trk_save_admin()
                log(f"ADMIN: library track saved to Tracks.txt: {t.name}  (start {_lt.fmt_pt(t.sf)}, {len(t.sectors)} sectors"
                    + (", point-to-point" if t.point_to_point else "") + ")")
                ui(fill_trk_tree)
                return index
            lap["admin_server"] = _lt.EditorServer(lambda: lap["admin"], on_save, admin=True)
        return lap["admin_server"]

    def do_trk_edit():
        sel = trk_selected()
        if len(sel) != 1:
            messagebox.showinfo(APP_NAME, "Select one track to edit.", parent=root)
            return
        iid = sel[0]
        if iid.startswith("a:"):
            url = editor_admin().open(int(iid[2:]))
        elif iid.startswith("u:"):
            url = editor().open(int(iid[2:]))
        else:
            name = iid[2:]
            if not messagebox.askyesno(APP_NAME, f"'{name}' is a GARW library track; its points aren't available here.\n\n"
                                       "Open the map at its location and draw your own version? Saving it creates a custom track "
                                       "with the same name, which replaces the library one on the device.", parent=root):
                return
            url = editor().open(-1, name)
        log(f"Track editor opened in your browser: {url}")
        trk_status.configure(text=f"Editor open in your browser ({url}). Save there; the list here updates by itself.")

    def do_trk_new():
        if lap["admin"]:
            ans = messagebox.askyesnocancel(APP_NAME, "Add the new track to the GARW library (Tracks.txt)?\n\n"
                                                      "Yes — Tracks.txt (admin)\nNo — your own UserTracks.txt", parent=root)
            if ans is None:
                return
            url = (editor_admin() if ans else editor()).open(-1)
            log(f"Track editor opened in your browser: {url}")
            return
        url = editor().open(-1)
        log(f"Track editor opened in your browser: {url}")

    def do_trk_dup():
        sel = trk_selected()
        if len(sel) == 1 and sel[0].startswith("a:"):
            adb = lap["admin"]
            src = adb.tracks[int(sel[0][2:])]
            name = ask_string(root, tk, ttk, "Duplicate library track", "Name for the copy (added to Tracks.txt):", src.name + " - Copy")
            if not name:
                return
            name = _lt.to_latin1(name.strip())     # as the dash will store it
            if adb.find(name) is not None:
                messagebox.showerror(APP_NAME, f"Tracks.txt already has a track called '{name}'.", parent=root)
                return
            t = _lt.Track.from_line(src.to_line())
            t.name = name
            adb.tracks.append(t)
            trk_save_admin()
            fill_trk_tree()
            log(f"ADMIN: library track duplicated: {src.name} → {name}")
            return
        if len(sel) != 1 or not sel[0].startswith("u:"):
            messagebox.showinfo(APP_NAME, "Select one custom track to duplicate (library tracks have no points to copy — use 'Edit on map…').", parent=root)
            return
        src = lap["db"].tracks[int(sel[0][2:])]
        name = ask_string(root, tk, ttk, "Duplicate track", "Name for the copy:", src.name + " - Copy")
        if not name:
            return
        name = _lt.to_latin1(name.strip())         # as the dash will store it
        if lap["db"].find(name) is not None:
            messagebox.showerror(APP_NAME, f"A custom track called '{name}' already exists.", parent=root)
            return
        t = _lt.Track.from_line(src.to_line())
        t.name = name
        lap["db"].tracks.append(t)
        trk_save_local()
        fill_trk_tree()
        log(f"Track duplicated: {src.name} → {name}")

    def do_trk_del():
        aidx = sorted((int(i[2:]) for i in trk_selected() if i.startswith("a:")), reverse=True)
        if aidx:
            adb = lap["admin"]
            names = [adb.tracks[i].name for i in aidx]
            if not messagebox.askyesno("Delete library tracks?", f"ADMIN: remove {len(names)} track(s) from the GARW library file Tracks.txt?\n\n  "
                                       + "\n  ".join(names[:15]) + ("\n  …" if len(names) > 15 else "")
                                       + "\n\n(The original file is backed up before the first change.)", icon="warning", parent=root):
                return
            for i in aidx:
                del adb.tracks[i]
            trk_save_admin()
            fill_trk_tree()
            log(f"ADMIN: deleted {len(names)} library track(s) from Tracks.txt: " + ", ".join(names))
            if not any(i.startswith("u:") for i in trk_selected()):
                return
        idx = sorted((int(i[2:]) for i in trk_selected() if i.startswith("u:")), reverse=True)
        if not idx:
            messagebox.showinfo(APP_NAME, "Select the custom track(s) to delete. Library tracks can't be deleted — they're built into the dash.", parent=root)
            return
        names = [lap["db"].tracks[i].name for i in idx]
        restored = [n for n in names if lap["lib"] and n in lap["lib"].by_name]
        if not messagebox.askyesno("Delete custom tracks?", f"Remove {len(names)} custom track(s) from UserTracks.txt?\n\n  " + "\n  ".join(names[:15])
                                   + ("\n  …" if len(names) > 15 else "")
                                   + (f"\n\nThe GARW library version of: {', '.join(restored)} will be used again." if restored else "")
                                   + "\n\n(The device is unchanged until you upload.)", icon="warning", parent=root):
            return
        for i in idx:
            del lap["db"].tracks[i]
        trk_save_local()
        fill_trk_tree()
        log(f"Deleted {len(names)} custom track(s): " + ", ".join(names))

    def do_trk_gmaps():
        sel = trk_selected()
        if len(sel) != 1:
            return
        iid = sel[0]
        if iid.startswith("a:"):
            t = lap["admin"].tracks[int(iid[2:])]
            p = t.sf or t.centre
        elif iid.startswith("u:"):
            t = lap["db"].tracks[int(iid[2:])]
            p = t.sf or t.centre
        else:
            e = lap["lib"].by_name.get(iid[2:])
            p = e.centre if e else None
        if p:
            import webbrowser
            webbrowser.open(_lt.google_maps_url(p, 15))

    def do_trk_open():
        path = filedialog.askopenfilename(title="Open a UserTracks.txt", filetypes=[("UserTracks", "*.txt"), ("All files", "*.*")], parent=root)
        if path:
            trk_load_local(path)

    def do_trk_saveas():
        dest = filedialog.asksaveasfilename(title="Save UserTracks.txt copy as…", initialfile="UserTracks.txt", defaultextension=".txt",
                                            filetypes=[("UserTracks", "*.txt")], parent=root)
        if dest:
            Path(dest).write_bytes(lap["db"].serialize())
            log(f"Saved a copy of UserTracks.txt → {dest}")

    def do_trk_download():
        if not lap_ready("UserTracks.txt"):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            with IC7Device(log, confirm) as dev:
                dev.require_laptimer()
                data = dev.read_text_file(_lt.USER_TRACKS_FILE)
                if data is None:
                    # Not there yet: create an empty one (standard header, no tracks). Local tracks stay as they are.
                    dev.write_text_file(_lt.USER_TRACKS_FILE, _lt.UserTrackDB().serialize(), "UserTracks.txt")
                    log(f"{_lt.USER_TRACKS_FILE} wasn't on the device — created an empty one. Your local custom tracks "
                        "are unchanged; 'Upload UserTracks.txt to device' sends them.")
                    return
            db = _lt.UserTrackDB.parse(data)
            if lap["db"].tracks and not confirm("Replace local custom tracks?", f"The device has {len(db.tracks)} custom track(s). Replace the "
                                                 f"{len(lap['db'].tracks)} in your local UserTracks.txt with them?"):
                log("Download cancelled — local custom tracks unchanged.")
                return
            lap["db"] = db
            lap["device_tracks"] = _lt.UserTrackDB.parse(data)
            lap["path"] = str(LOCAL_USER_TRACKS)
            trk_save_local()
            ui(fill_trk_tree)
            log(f"Downloaded {len(db.tracks)} custom track(s) from the device → {LOCAL_USER_TRACKS}")
        start(worker)

    def do_trk_upload():
        db = lap["db"]
        if db is None:
            return
        if not lap_ready("UserTracks.txt"):
            return
        bad = [(t.name, p) for t in db.tracks for p in t.problems()]
        if bad:
            messagebox.showerror(APP_NAME, "Fix these before uploading:\n\n" + "\n".join(f"{n}: {p}" for n, p in bad[:12]), parent=root)
            return
        replaces = [t.name for t in db.tracks if lap["lib"] and t.name in lap["lib"].by_name]
        if not messagebox.askyesno("Upload UserTracks.txt?",
                                   f"Send {len(db.tracks)} custom track(s) to {_lt.USER_TRACKS_FILE}, replacing the UserTracks.txt on the device?"
                                   + (f"\n\nThese replace GARW library tracks of the same name: {', '.join(replaces[:8])}" + (" …" if len(replaces) > 8 else "") if replaces else "")
                                   + "\n\nThe GARW binary restarts afterwards so the lap timer reloads them.", icon="warning", parent=root):
            return

        def worker():
            if not gui_preflight():
                raise RuntimeError(f"GARW device not reachable at {HOST}.")
            log("=" * 60)
            log(f"USER TRACKS: {len(db.tracks)} custom track(s) → {_lt.USER_TRACKS_FILE}")
            with IC7Device(log, confirm) as dev:
                dev.require_laptimer()
                old = dev.read_text_file(_lt.USER_TRACKS_FILE)
                if old:
                    bak = CONFIG_DIR / "tracks_backups" / f"UserTracks_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
                    bak.parent.mkdir(parents=True, exist_ok=True)
                    bak.write_bytes(old)
                    log(f"  previous UserTracks.txt from the device backed up → {bak}")
                dev.write_text_file(_lt.USER_TRACKS_FILE, db.serialize(), "UserTracks.txt")
                lap["device_tracks"] = _lt.UserTrackDB.parse(db.serialize())
                ui(fill_trk_tree)
                log("Restarting the GARW binary so the lap timer reloads the tracks …")
                try:
                    dev.restart_dash_app()
                except Exception as e:
                    log(f"WARNING: could not restart the GARW binary ({e}) — reboot the device to apply.")
            log("Done.")
            ui(lambda: messagebox.showinfo(APP_NAME, f"{len(db.tracks)} custom track(s) uploaded to the device.", parent=root))
        start(worker)

    trk_new_btn.configure(command=do_trk_new)
    trk_edit_btn.configure(command=do_trk_edit)
    trk_dup_btn.configure(command=do_trk_dup)
    trk_del_btn.configure(command=do_trk_del)
    trk_gmaps_btn.configure(command=do_trk_gmaps)
    trk_open_btn.configure(command=do_trk_open)
    trk_saveas_btn.configure(command=do_trk_saveas)
    trk_refresh_btn.configure(command=do_lap_refresh)
    trk_download_btn.configure(command=do_trk_download)
    trk_upload_btn.configure(command=do_trk_upload)
    trk_tree.bind("<Double-1>", lambda e: do_trk_edit())
    if _lt:
        trk_load_library()
        trk_load_admin()
        trk_load_local()
    else:
        trk_status.configure(text="laptimer.py is missing next to garw_genie.py — the Lap Timer tab is unavailable.")

    finish_page(page_lap, tab_lap)
    tab_lap = page_lap
    # ---------- Tab: Lap Analysis (lapanalysis package; the full window is its Qt UI in a second process) ----------
    page_la, tab_la = tab_la, scroll_page(tab_la)
    la = {"session": None, "path": None, "result": None}

    def la_full_available() -> Tuple[bool, str]:
        import importlib.util
        missing = [m for m in ("PySide6", "pyqtgraph") if importlib.util.find_spec(m) is None]
        return (not missing, ("missing " + ", ".join(missing)) if missing else "")

    la_top = ttk.Frame(tab_la)
    la_top.grid(row=0, column=0, columnspan=2, sticky="ew")
    la_open_btn = ttk.Button(la_top, text="Open log…", style="Accent.TButton")
    la_open_btn.pack(side="left")
    la_file_lbl = ttk.Label(la_top, style="Muted.TLabel", text="No log open — a .vbo, Garmin .fit or CSV data log.")
    la_file_lbl.pack(side="left", padx=(12, 0))
    la_full_btn = ttk.Button(la_top, text="▶  Open full analysis window", style="Big.Accent.TButton")
    la_full_btn.pack(side="right")
    # Software graphics for the full analysis window: kept on once chosen after a graphics-driver freeze, so a
    # laptop whose driver can't cope doesn't freeze again every time (turn it off here after a driver update).
    la_soft_gl = tk.BooleanVar(value=bool(cfg.get("la_software_gl", False)))

    def la_soft_changed():
        cfg["la_software_gl"] = bool(la_soft_gl.get())
        save_config(cfg)
    ttk.Checkbutton(la_top, text="Software graphics", variable=la_soft_gl,
                    command=la_soft_changed).pack(side="right", padx=(0, 12))
    la_units = tk.StringVar(value=cfg.get("la_units", "Imperial (mph, ft)"))
    la_units_cb = ttk.Combobox(la_top, textvariable=la_units, state="readonly", width=16,
                               values=("Imperial (mph, ft)", "Metric (km/h, m)"))
    la_units_cb.pack(side="right", padx=(0, 18))
    ttk.Label(la_top, text="Units:", style="Muted.TLabel").pack(side="right", padx=(0, 4))

    la_left = ttk.Frame(tab_la)
    la_left.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
    la_tree = ttk.Treeview(la_left, columns=("lap", "time", "delta", "status"), show="headings", height=14, selectmode="browse")
    for c, t, w, an in (("lap", "Lap", 50, "center"), ("time", "Time", 90, "e"), ("delta", "Δ best", 80, "e"), ("status", "", 150, "w")):
        la_tree.heading(c, text=t)
        la_tree.column(c, width=w, anchor=an, stretch=(c == "status"))
    la_tree.grid(row=0, column=0, sticky="nsew")
    la_sb1 = ttk.Scrollbar(la_left, command=la_tree.yview)
    la_sb1.grid(row=0, column=1, sticky="ns")
    la_tree.configure(yscrollcommand=la_sb1.set)
    la_left.rowconfigure(0, weight=1)
    la_left.columnconfigure(0, weight=1)
    la_ref_row = ttk.Frame(la_left)
    la_ref_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
    ttk.Label(la_ref_row, text="Compare against:", style="Muted.TLabel").pack(side="left")
    la_ref = tk.StringVar(value="Fastest clean lap")
    la_ref_cb = ttk.Combobox(la_ref_row, textvariable=la_ref, state="readonly", width=18, values=("Fastest clean lap",))
    la_ref_cb.pack(side="left", padx=(6, 0))

    la_right = ttk.Frame(tab_la)
    la_right.grid(row=1, column=1, sticky="nsew", pady=(10, 0), padx=(12, 0))
    la_text = tk.Text(la_right, wrap="none", state="disabled", font=mono, bg=P["field"], fg=P["text"],
                      relief="flat", bd=0, padx=10, pady=8, highlightthickness=0)
    la_text.grid(row=0, column=0, sticky="nsew")
    la_sb2 = ttk.Scrollbar(la_right, command=la_text.yview)
    la_sb2.grid(row=0, column=1, sticky="ns")
    la_sb3 = ttk.Scrollbar(la_right, orient="horizontal", command=la_text.xview)
    la_sb3.grid(row=1, column=0, sticky="ew")
    la_text.configure(yscrollcommand=la_sb2.set, xscrollcommand=la_sb3.set)
    la_right.rowconfigure(0, weight=1)
    la_right.columnconfigure(0, weight=1)
    tab_la.rowconfigure(1, weight=1)
    tab_la.columnconfigure(0, weight=0)
    tab_la.columnconfigure(1, weight=1)
    la_hint = ttk.Label(tab_la, style="Muted.TLabel", justify="left", wraplength=900,
              text=("Video: give the video file the same name as the log and keep it in the same folder — e.g. "
                    "S0001_house_loop.csv + S0001_house_loop.MP4 — and the full analysis window shows it "
                    "automatically (GoPro clips also sync themselves). Otherwise use Open video… in that window."))
    la_hint.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
    page_la.bind("<Configure>", lambda e: la_hint.configure(wraplength=max(300, e.width - 40)), add="+")

    la_bot = ttk.Frame(tab_la)
    la_bot.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
    la_html_btn = ttk.Button(la_bot, text="Export HTML report…")
    la_html_btn.pack(side="left")
    la_csv_btn = ttk.Button(la_bot, text="Export corner CSV…")
    la_csv_btn.pack(side="left", padx=(6, 0))
    la_status = ttk.Label(la_bot, style="Muted.TLabel", text="")
    la_status.pack(side="left", padx=(14, 0))

    def la_set_text(txt: str):
        la_text.configure(state="normal")
        la_text.delete("1.0", "end")
        la_text.insert("1.0", txt)
        la_text.configure(state="disabled")

    def la_unit_system():
        from lapanalysis.units import IMPERIAL, METRIC
        return IMPERIAL if la_units.get().startswith("Imperial") else METRIC

    def la_open(path: Optional[str] = None):
        if _la is None:
            messagebox.showerror(APP_NAME, "Lap Analysis needs numpy:  pip install numpy\n\n" + _LA_ERROR, parent=root)
            return
        if not path:
            start_dir = cfg.get("la_last_dir") or cfg.get("lapdata_dir") or str(Path.home())
            path = filedialog.askopenfilename(title="Open a data log", initialdir=start_dir, parent=root,
                                              filetypes=[("Data logs", "*.vbo *.fit *.csv *.tsv *.txt"), ("All files", "*.*")])
            if not path:
                return
        cfg["la_last_dir"] = str(Path(path).parent)
        save_config(cfg)

        def worker():
            from lapanalysis.parser import open_log
            from lapanalysis import trackmatch
            log(f"Lap Analysis: reading {path} …")
            vbo = open_log(path)
            # point-to-point courses (hillclimb, autocross) from the tracks this app knows
            known = (list(lap["db"].tracks) if lap.get("db") else []) + (list(lap["admin"].tracks) if lap.get("admin") else [])
            trackmatch.register_tracks(known or load_course_tracks())
            session = trackmatch.session_for(vbo)
            for level, text in getattr(vbo, "dash_health", []) or []:
                if level == "warn":                         # worth acting on: a failing stick, a key-off that froze
                    log(f"WARNING: LapTimer: {text}")
            if session.mode == "p2p":
                log(f"Lap Analysis: {session.sf_source}")
            la.update(session=session, path=path, result=None)
            if getattr(session, "mode", "laps") == "runs":
                log(f"Lap Analysis: {len(session.laps)} straight-line run(s) (taken from the log's run column).")
            elif getattr(session, "mode", "laps") == "p2p":
                done = [l for l in session.laps if not getattr(l, "unfinished", False)]
                log(f"Lap Analysis: {len(done)} start-to-finish run(s)"
                    + (f", {len(session.laps) - len(done)} unfinished (never reached the finish)." if len(done) < len(session.laps) else "."))
            else:
                n_res = sum(1 for l in session.laps if getattr(l, "resumed", False))
                log(f"Lap Analysis: {len(session.laps)} lap(s), {len(session.valid_laps)} clean"
                    + (f", {n_res} resumed." if n_res else "."))
            ui(la_fill)
        start(worker)

    def la_fill():
        from lapanalysis.report import fmt_time, fmt_delta, session_summary, lap_time_text, delta_text
        s = la["session"]
        la_tree.delete(*la_tree.get_children())
        _track = getattr(getattr(s, "vbo", None), "track_name", "") if s else ""
        la_file_lbl.configure(text=os.path.basename(la["path"] or "") + (f"  ·  {_track}" if _track else ""))
        if not s or not s.laps:
            la_set_text("No laps found in this log. The start/finish line may be missing — open the full analysis window to set one.")
            return
        best = s.best_lap()
        runs = getattr(s, "mode", "laps") == "runs"
        common = min((l.length for l in s.laps), default=0.0)
        la_tree.heading("lap", text="Run" if runs or getattr(s, "mode", "") == "p2p" else "Lap")
        for lap in s.laps:
            if runs and best:      # straight-line runs differ in length: compare over the distance all covered
                import numpy as _np
                d = float(_np.interp(common, lap.s, lap.t) - _np.interp(common, best.s, best.t))
            else:
                d = (lap.lap_time - best.lap_time) if best else 0.0
            status = ("★ fastest" if best is lap else "") if lap.valid else ("excluded" + (f" — {lap.note}" if lap.note else ""))
            if runs:
                status = ("★ quickest  " if best is lap else "") + lap.note
            if getattr(lap, "unfinished", False):
                status = f"{lap.note} ({fmt_time(lap.lap_time)} driven)"
            elif getattr(lap, "resumed", False):
                status = lap.note                      # "Resumed — …": shown with its time, never ranked
            la_tree.insert("", "end", iid=str(lap.number), values=(lap.number, lap_time_text(lap),
                                                                     "" if best is lap else delta_text(lap, best, d), status),
                           tags=("best",) if best is lap else ("bad",) if not lap.valid else ())
        la_tree.tag_configure("best", foreground=P["ok"])
        la_tree.tag_configure("bad", foreground=P["muted"])
        la_ref_cb.configure(values=["Fastest clean lap"] + [f"Lap {l.number}" for l in s.laps])
        la_ref.set("Fastest clean lap")
        la_set_text(session_summary(s) + "\n\nSelect a lap on the left to analyse it against the reference lap.")
        if best:
            la_tree.selection_set(str(best.number))
            la_tree.see(str(best.number))

    def la_analyse(*_):
        s = la["session"]
        sel = la_tree.selection()
        if not s or not sel:
            return
        lap_n = int(sel[0])
        ref_n = None if la_ref.get().startswith("Fastest") else int(la_ref.get().split()[-1])
        units = la_unit_system()
        cfg["la_units"] = la_units.get()
        la_status.configure(text=f"Analysing lap {lap_n} …")

        def worker():
            from lapanalysis.insights import analyse
            from lapanalysis.report import insight_report, quality_block, session_summary
            result = analyse(s, lap_number=lap_n, reference_number=ref_n, units=units)
            txt = (session_summary(s) + "\n\n" + quality_block(s, result.corners, units) + "\n\n"
                   + insight_report(result, s, units=units))
            la["result"] = result

            def show():
                la_set_text(txt)
                ref = result.reference
                la_status.configure(text=f"Lap {result.lap.number}" + (f" vs lap {ref.number}" if ref and ref is not result.lap else "")
                                         + f" — {len(result.corners)} corners")
            ui(show)
        start(worker, reset_progress=False)

    def la_export_html():
        if not la["result"]:
            messagebox.showinfo(APP_NAME, "Open a log and pick a lap first.", parent=root)
            return
        base = os.path.splitext(os.path.basename(la["path"]))[0]
        dest = filedialog.asksaveasfilename(title="Save HTML report", initialfile=f"{base}_lap{la['result'].lap.number}.html",
                                            defaultextension=".html", filetypes=[("HTML", "*.html")], parent=root)
        if not dest:
            return
        from lapanalysis.export import session_html
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(session_html(la["result"], la["session"], la_unit_system()))
        log(f"Lap Analysis: HTML report → {dest}")
        open_folder(str(Path(dest).parent))

    def la_export_csv():
        if not la["result"]:
            messagebox.showinfo(APP_NAME, "Open a log and pick a lap first.", parent=root)
            return
        base = os.path.splitext(os.path.basename(la["path"]))[0]
        dest = filedialog.asksaveasfilename(title="Save per-corner metrics", initialfile=f"{base}_corners.csv",
                                            defaultextension=".csv", filetypes=[("CSV", "*.csv")], parent=root)
        if not dest:
            return
        import csv as _csv
        rows = [m.as_row() for m in la["result"].metrics]
        with open(dest, "w", newline="", encoding="utf-8") as fh:
            if rows:
                w = _csv.DictWriter(fh, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
        log(f"Lap Analysis: {len(rows)} corner(s) → {dest}")

    LA_LOG = LOG_DIR / "lap_analysis.log"
    la_proc = {"p": None}

    def la_open_full(safe_gl: bool = False):
        ok, why = la_full_available()
        if not ok:
            messagebox.showerror(APP_NAME, f"The full analysis window needs PySide6 and pyqtgraph ({why}).\n\n"
                                           "pip install PySide6 pyqtgraph   (they're in requirements.txt and bundled in the builds)", parent=root)
            return
        if la_proc["p"] is not None and la_proc["p"].poll() is None and not safe_gl:
            if not messagebox.askyesno(APP_NAME, "The full analysis window is already running.\n\n"
                                                 "If you can't see it, close that one and open a fresh window?", parent=root):
                return
            try:
                la_proc["closing"] = la_proc["p"]          # our kill — not a crash to report
                la_proc["p"].kill()
                la_proc["p"].wait(timeout=5)
            except Exception:
                pass
            log("Lap Analysis: closed the previous full analysis window.")
        cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)]) + ["--lap-analysis"]
        if la["path"]:
            cmd.append(la["path"])
        env = dict(os.environ)
        # A one-file build must start a fresh, independent copy of itself: without this the child reuses this
        # process's unpacked temp folder, which is deleted when GARW Genie closes (PyInstaller >= 6.9).
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        if safe_gl:
            env["QT_OPENGL"] = "software"            # Qt's bundled software renderer (Windows) — no GPU driver needed
            env["LAPANALYSIS_SAFE_GL"] = "1"
            if platform.system() == "Linux":
                env["LIBGL_ALWAYS_SOFTWARE"] = "1"   # Mesa's CPU renderer instead of the GPU driver
        try:
            LA_LOG.parent.mkdir(parents=True, exist_ok=True)
            out = open(LA_LOG, "w", encoding="utf-8", errors="replace")
            out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  launching: {cmd}{'  (software OpenGL)' if safe_gl else ''}\n")
            out.flush()
            extra = {}
            if platform.system() == "Windows":
                # The app-wide wrapper that hides console windows also sets STARTF_USESHOWWINDOW + SW_HIDE, and
                # Windows applies that to a GUI program's FIRST window: the Qt window then exists but stays
                # invisible. Pass our own STARTUPINFO (the wrapper leaves it alone) asking for a normal window.
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 1                   # SW_SHOWNORMAL
                extra["startupinfo"] = si
            p = subprocess.Popen(cmd, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **extra)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't start the full analysis window:\n{e}", parent=root)
            return
        la_proc["p"] = p
        la_full_btn.configure(state="disabled", text="Opening…")
        la_status.configure(text="Opening the full analysis window — the first launch can take up to a minute.")
        log("Lap Analysis: full analysis window opening" + (f" with {os.path.basename(la['path'])}" if la["path"] else "")
            + (" (software graphics)" if safe_gl else "") + " …")

        def watch():
            t0 = time.time()
            ready = False
            while time.time() - t0 < 180:
                rc = p.poll()
                try:
                    txt = LA_LOG.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    txt = ""
                if "LAPANALYSIS_READY" in txt:
                    ready = True
                    break
                if rc is not None:
                    break
                time.sleep(0.5)
            ui(la_full_btn.configure, {"state": "normal", "text": "▶  Open full analysis window"})
            if ready:
                ui(la_status.configure, {"text": "Full analysis window open."})
                log("Lap Analysis: full analysis window is open.")
                watch_running()
                return
            rc = p.poll()
            if rc is None:          # still starting after 3 minutes — leave it, just stop waiting
                ui(la_status.configure, {"text": "Still starting… (see Logs → lap_analysis.log)"})
                return
            tail = "\n".join([ln for ln in txt.splitlines() if ln.strip()][-12:])
            log(f"Lap Analysis: the full analysis window exited (code {rc}). Last output:\n{tail}")
            if not safe_gl:
                log("Lap Analysis: retrying with software graphics …")
                ui(la_open_full, True)
                return

            def fail():
                la_status.configure(text="The full analysis window couldn't start — details in the log.")
                messagebox.showerror(APP_NAME, "The full analysis window couldn't start, even in software graphics mode.\n\n"
                                               f"Last output (also in {LA_LOG}):\n\n{tail[-1500:] or '(nothing)'}", parent=root)
            ui(fail)
        def watch_running():
            """After it opened: if the window later dies on its own (a crash rather than being closed), say so
            and keep the evidence — otherwise it just vanishes with nothing in the main log."""
            while p.poll() is None:
                time.sleep(1.0)
            rc = p.returncode
            if rc == 0 or la_proc.get("closing") is p or rc in (-2, -15, -1):   # closed, or SIGINT/SIGTERM/SIGHUP
                log("Lap Analysis: full analysis window closed.")
                return
            why = la_exit_reason(rc)
            try:
                txt = LA_LOG.read_text(encoding="utf-8", errors="replace")
            except OSError:
                txt = ""
            lines = [ln for ln in txt.splitlines() if ln.strip() and "LAPANALYSIS_READY" not in ln]
            tail = "\n".join(lines[-25:])
            # keep a copy: the next launch starts lap_analysis.log afresh. It ends with how the process ended,
            # which the window itself can't write (the exit code only exists once it's gone).
            saved = LA_LOG.with_name("lap_analysis_crash.log")
            try:
                saved.write_text(txt.rstrip("\n") + f"\n{datetime.now():%Y-%m-%d %H:%M:%S}  the window ended: {why}\n",
                                 encoding="utf-8")
            except OSError:
                saved = LA_LOG
            log(f"Lap Analysis: the full analysis window closed unexpectedly ({why}). "
                f"Full details in {saved}. Last output:\n{tail or '(nothing)'}")
            if la_proc["p"] is not p:
                return                          # a newer window is already open

            def ask():
                la_status.configure(text=f"The full analysis window closed unexpectedly ({why}).")
                extra = ""
                if not safe_gl:
                    extra = ("\n\nReopen it with software graphics? That avoids the graphics driver, which is the "
                             "usual cause of this, at some cost in smoothness. It stays on for this computer "
                             "(the Software graphics box beside the Open button turns it off again).")
                msg = (f"The full analysis window closed unexpectedly ({why}).\n\n"
                       f"Details were saved to {saved} (Logs… button) — please include that file "
                       f"when reporting this.{extra}")
                if safe_gl:
                    messagebox.showerror(APP_NAME, msg, parent=root)
                elif messagebox.askyesno(APP_NAME, msg, parent=root):
                    la_soft_gl.set(True)
                    la_soft_changed()
                    la_open_full(True)
            ui(ask)

        threading.Thread(target=watch, daemon=True).start()

    def la_exit_reason(rc) -> str:
        if rc is not None and rc < 0:
            import signal as _sig
            try:
                name = _sig.Signals(-rc).name
            except (ValueError, AttributeError):
                name = f"signal {-rc}"
            hint = {"SIGKILL": "killed — often the system running out of memory",
                    "SIGSEGV": "crashed", "SIGABRT": "aborted", "SIGBUS": "crashed"}.get(name, "stopped")
            return f"{hint}, {name}"
        if rc is not None and rc > 0x7FFFFFFF:          # Windows NTSTATUS crash codes
            known = {0xC0000005: "crashed: access violation", 0xC0000409: "crashed: fast fail / stack buffer overrun "
                     "(how Qt and some drivers stop a process)", 0xC0000374: "crashed: heap corruption",
                     0xC00000FD: "crashed: stack overflow", 0x80000003: "crashed: breakpoint (an assertion)",
                     0xC000001D: "crashed: illegal instruction",
                     0xCFFFFFFF: "stopped responding and was ended (Windows' 'not responding' close)", 0xC0000094: "crashed: integer divide by zero"}
            return f"{known.get(rc, 'crashed')}, exit code 0x{rc:08X}"
        if rc == 3 and platform.system() == "Windows":
            return "aborted, exit code 3"
        return f"exit code {rc}"

    la_open_btn.configure(command=la_open)
    la_full_btn.configure(command=lambda: la_open_full(bool(la_soft_gl.get())))
    la_html_btn.configure(command=la_export_html)
    la_csv_btn.configure(command=la_export_csv)
    la_tree.bind("<<TreeviewSelect>>", la_analyse)
    la_ref_cb.bind("<<ComboboxSelected>>", la_analyse)
    la_units_cb.bind("<<ComboboxSelected>>", la_analyse)
    if _la is None:
        la_set_text("Lap Analysis isn't available: " + _LA_ERROR
                    + ("" if _LA_ERROR.startswith("the 'lapanalysis' folder")
                       else "\n\nInstall the requirements:  pip install -r requirements.txt"))
    else:
        la_set_text("Open a .vbo, Garmin .fit or CSV data log to see its laps.\n\n"
                    "Pick a lap for a corner-by-corner report against the fastest clean lap (or any lap you choose), "
                    "export it as an HTML report or a CSV, or open the full analysis window for plots, the track map, "
                    "3D view, video sync and overlays.")

    finish_page(page_la, tab_la)
    tab_la = page_la
    page_veh, tab_veh = tab_veh, scroll_page(tab_veh)   # page_veh = the notebook page
    # ---------- Vehicle Setup tab (IC7 vehicle.txt over Wi-Fi) ----------
    # Laid out like the SETTINGS panel of the IC7's own web page, in Genie's own colours and type (the
    # IC7 page's were bg #101214, panel #1b1f23, edge #343b42, button #2a3036, accent #e8a33d).
    WEB = {"bg": P["panel"], "panel": P["field"], "edge": P["line"], "button": P["hover"], "hover": P["sel"],
           "accent": P["accent"], "on_accent": "#111318", "text": P["text"], "muted": P["muted"],
           "ok": P["ok"], "bad": P["err"]}
    WEB_RADIUS = {"button": 5, "card": 6, "row": 5}   # Genie's flat look: only slightly rounded
    import tkinter.font as vehicle_tkfont
    vehicle_base_font = vehicle_tkfont.Font(font=ttk.Style().lookup("TLabel", "font") or "TkDefaultFont")

    def web_font(scale, weight="normal"):
        size = vehicle_base_font.cget("size") or 10
        return vehicle_tkfont.Font(family=vehicle_base_font.cget("family"), size=round(size * scale), weight=weight)

    WEB_FONT, WEB_SMALL, WEB_BOLD, WEB_TITLE = web_font(1.0), web_font(0.92), web_font(1.0, "bold"), web_font(1.25, "bold")

    def genie_case(text):
        """'SEND AND APPLY' -> 'Send and apply': Genie's buttons are in sentence case."""
        if not text.isupper():
            return text
        words = text.lower().split(" ")
        words = [{"ic7": "IC7", "can": "CAN"}.get(word, word) for word in words]
        joined = " ".join(words)
        return joined[:1].upper() + joined[1:]
    web_style = ttk.Style()
    for web_name in ("Web.TEntry", "Web.TCombobox"):
        web_style.configure(web_name, fieldbackground=WEB["button"], background=WEB["button"], foreground=WEB["text"],
                            insertcolor=WEB["text"], arrowcolor=WEB["muted"], bordercolor=WEB["edge"],
                            lightcolor=WEB["edge"], darkcolor=WEB["edge"], padding=6)
        web_style.map(web_name, fieldbackground=[("disabled", WEB["panel"]), ("readonly", WEB["button"])],
                      background=[("disabled", WEB["panel"])],
                      foreground=[("disabled", WEB["muted"]), ("readonly", WEB["text"])],
                      selectbackground=[("readonly", WEB["button"])], selectforeground=[("readonly", WEB["text"])],
                      **{edge: [("focus", WEB["accent"])] for edge in ("bordercolor", "lightcolor", "darkcolor")})

    def web_rounded(canvas, left, top, right, bottom, radius, fill, outline=""):
        points = [left + radius, top, right - radius, top, right, top, right, top + radius, right, bottom - radius,
                  right, bottom, right - radius, bottom, left + radius, bottom, left, bottom, left, bottom - radius,
                  left, top + radius, left, top]
        canvas.create_polygon(points, smooth=True, fill=fill, outline=outline, width=2 if outline else 0)

    def web_label(parent, text="", font=WEB_FONT, colour="text", background="panel"):
        return tk.Label(parent, text=text, font=font, fg=WEB[colour], bg=WEB[background], anchor="w", justify="left")

    class WebButton(tk.Canvas):
        """A rounded button. configure() takes text, command, state and lit (amber outline), as a ttk.Button would."""

        def __init__(self, parent, text, command=None, primary=False, font=WEB_BOLD, tall=1.0, background="bg"):
            self.look = {"text": text, "command": command, "state": "normal", "lit": False}
            self.primary, self.font, self.over = primary, font, False
            super().__init__(parent, width=font.measure(genie_case(text)) + 34, height=round((font.metrics("linespace") + 22) * tall),
                             bg=WEB[background], highlightthickness=0, takefocus=1, cursor="hand2")
            for event in ("<Configure>", "<FocusIn>", "<FocusOut>"):
                self.bind(event, lambda _e: self.draw())
            self.bind("<Enter>", lambda _e: self.hover(True))
            self.bind("<Leave>", lambda _e: self.hover(False))
            self.bind("<ButtonRelease-1>", self.released)
            self.bind("<Return>", lambda _e: self.press())
            self.bind("<space>", lambda _e: self.press())

        def configure(self, **options):
            mine = {name: options.pop(name) for name in list(options) if name in self.look}
            self.look.update(mine)
            if options:
                super().configure(**options)
            if mine:
                self.draw()

        def cget(self, name):
            return self.look[name] if name in self.look else super().cget(name)

        def hover(self, over):
            self.over = over
            self.draw()

        def released(self, event):
            if 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height():
                self.press()

        def press(self):
            if str(self.look["state"]) != "disabled" and self.look["command"]:
                self.look["command"]()

        def draw(self):
            width, height = self.winfo_width(), self.winfo_height()
            off = str(self.look["state"]) == "disabled"
            fill = WEB["accent"] if self.primary and not off else WEB["hover"] if self.over and not off else WEB["button"]
            colour = WEB["muted"] if off else WEB["on_accent"] if self.primary else WEB["accent"] if self.look["lit"] else WEB["text"]
            focused = self.focus_get() is self if self.winfo_viewable() else False
            self.delete("all")
            web_rounded(self, 2, 2, width - 2, height - 2, WEB_RADIUS["button"], fill,
                        WEB["accent"] if self.look["lit"] else WEB["muted"] if focused else "")
            self.create_text(width / 2, height / 2, text=genie_case(self.look["text"]), font=self.font, fill=colour)

    class WebCard(tk.Frame):
        """A rounded panel to put widgets on; mark(True) gives it the amber "changed" outline."""

        def __init__(self, parent):
            super().__init__(parent, bg=WEB["bg"])
            self.marked = False
            self.back = tk.Canvas(self, width=1, height=1, bg=WEB["bg"], highlightthickness=0)
            self.back.place(x=0, y=0, relwidth=1, relheight=1)
            self.back.bind("<Configure>", lambda _e: self.draw())

        def mark(self, marked):
            if marked != self.marked:
                self.marked = marked
                self.draw()

        def draw(self):
            self.back.delete("all")
            web_rounded(self.back, 2, 2, self.back.winfo_width() - 2, self.back.winfo_height() - 2, WEB_RADIUS["card"], WEB["panel"],
                        WEB["accent"] if self.marked else "")

    class WebRow(WebCard):
        """One setting: its name and a small line of help on the left, the field(s) on the right."""

        def __init__(self, parent, title, hint):
            super().__init__(parent)
            self.hint, self.meaning, self.entries = hint, "", []
            self.columnconfigure(0, weight=1, minsize=190)
            self.title_label = web_label(self, title)
            self.title_label.grid(row=0, column=0, sticky="w", padx=(16, 10), pady=(8, 0))
            self.help_label = web_label(self, hint, WEB_SMALL, "muted")
            self.help_label.configure(width=1)   # takes the room there is and wraps, never asks for more
            self.help_label.grid(row=1, column=0, sticky="ew", padx=(16, 10), pady=(0, 8))
            self.holder = tk.Frame(self, bg=WEB["panel"])
            self.holder.grid(row=0, column=2, rowspan=2, sticky="e", padx=(0, 12), pady=8)
            self.help_label.bind("<Configure>", lambda event: self.help_label.configure(wraplength=max(120, event.width - 4)))

        def choice(self, variable, values, width, chosen):
            field = ttk.Combobox(self.holder, textvariable=variable, values=values, state="readonly", width=width,
                                 font=WEB_FONT, height=12, style="Web.TCombobox")
            popdown = field.tk.call("ttk::combobox::PopdownWindow", field)
            field.tk.call(f"{popdown}.f.l", "configure", "-font", WEB_FONT, "-selectborderwidth", 7)
            field.bind("<<ComboboxSelected>>", lambda _e: chosen())
            for wheel in ("<MouseWheel>", "<Button-4>", "<Button-5>"):   # Tk would change the value as the wheel passes over
                field.bind(wheel, lambda _e: "break")
            return self.add(field, "readonly")

        def entry(self, variable, width):
            return self.add(ttk.Entry(self.holder, textvariable=variable, width=width, font=WEB_FONT, style="Web.TEntry"), "normal")

        def add(self, field, normal_state):
            field.pack(side="left")
            self.entries.append((field, normal_state))
            return field

        def say(self, title=None, hint=None, meaning=None):
            """The help line shows what the value means when there is something to say, else the hint."""
            if title is not None:
                self.title_label.configure(text=title)
            self.hint = self.hint if hint is None else hint
            self.meaning = self.meaning if meaning is None else meaning
            self.help_label.configure(text=self.meaning or self.hint)

        def enable(self, enabled):
            for field, normal_state in self.entries:
                field.configure(state=normal_state if enabled else "disabled")
            self.title_label.configure(fg=WEB["text" if enabled else "muted"])

    class WebList(tk.Canvas):
        """The lines as cards: number, name, where the value comes from; an amber dot marks a changed line."""

        def __init__(self, parent, picked):
            self.row_height = WEB_FONT.metrics("linespace") + 18
            super().__init__(parent, width=1, height=self.row_height * 9, bg=WEB["bg"], highlightthickness=0,
                             takefocus=1, yscrollincrement=self.row_height // 2)
            self.items, self.chosen, self.picked = [], None, picked
            self.bind("<Configure>", lambda _e: self.draw())
            self.bind("<Button-1>", self.clicked)
            self.bind("<Up>", lambda _e: self.step(-1))
            self.bind("<Down>", lambda _e: self.step(1))
            self.bind("<MouseWheel>", lambda event: self.wheel(-1 if event.delta > 0 else 1))
            self.bind("<Button-4>", lambda _e: self.wheel(-1))
            self.bind("<Button-5>", lambda _e: self.wheel(1))

        def show(self, items, chosen):
            self.items, self.chosen = items, chosen
            self.draw()

        def wheel(self, direction):
            if len(self.items) * self.row_height > self.winfo_height():
                self.yview_scroll(direction * 2, "units")
            return "break"

        def clicked(self, event):
            self.focus_set()
            index = int(self.canvasy(event.y) // self.row_height)
            if 0 <= index < len(self.items):
                self.picked(self.items[index]["line"])

        def step(self, direction):
            lines = [item["line"] for item in self.items]
            if self.chosen in lines:
                index = min(max(lines.index(self.chosen) + direction, 0), len(lines) - 1)
                self.picked(lines[index])
                self.see(index)
            return "break"

        def see(self, index):
            total = max(len(self.items) * self.row_height, 1)
            top, bottom = self.canvasy(0), self.canvasy(self.winfo_height())
            if index * self.row_height < top:
                self.yview_moveto(index * self.row_height / total)
            elif (index + 1) * self.row_height > bottom:
                self.yview_moveto(((index + 1) * self.row_height - self.winfo_height()) / total)

        def draw(self):
            self.delete("all")
            width = self.winfo_width()
            self.configure(scrollregion=(0, 0, width, max(len(self.items) * self.row_height, self.winfo_height())))
            number_width = WEB_SMALL.measure("00")
            for index, item in enumerate(self.items):
                top, middle = index * self.row_height, (index + 0.5) * self.row_height
                picked = item["line"] == self.chosen
                web_rounded(self, 2, top + 2, width - 2, top + self.row_height - 2, WEB_RADIUS["row"],
                            WEB["button"] if picked else WEB["panel"], WEB["accent"] if picked else "")
                if item["changed"]:
                    self.create_oval(9, middle - 4, 17, middle + 4, fill=WEB["accent"], outline="")
                self.create_text(24 + number_width, middle, text=item["line"], anchor="e", font=WEB_SMALL, fill=WEB["muted"])
                label = self.create_text(34 + number_width, middle, text=item["name"], anchor="w", font=WEB_FONT, fill=WEB["text"])
                room = width - 14 - self.bbox(label)[2] - 10
                note = item["note"]
                while note and WEB_SMALL.measure(note) > room:   # a long name leaves less room for the source
                    note = note[:-2].rstrip() + "…" if len(note) > 3 else ""
                self.create_text(width - 14, middle, text=note, anchor="e", font=WEB_SMALL, fill=WEB["muted"])

    # the VehicleFile being edited and where it came from. Each line's values are text, keyed by (section, line
    # number) in "rows"; "loaded" is the same as read, for the change marks; "form" is what the right side shows
    veh = {"file": None, "source": "", "on_ic7": False, "rows": {}, "loaded": {}, "head_loaded": None,
           "section": "channels", "line": None, "form": None, "fields": {}, "filling": False, "last_line": {}, "safe": None, "keep_name": False, "folder": "",
           "status_tone": "muted", "edit_curve_button": None}
    VEHICLE_FIELDS = {
        "channels": (("source", "Source", "What the value comes from"),
                     ("low_byte", "Low byte", "Second byte for a 16-bit value (0 = 8-bit value)"),
                     ("can_id", "CAN ID (hex)", "The CAN message it is in (0 = none). Lines 1-22 also set the CAN filter"),
                     ("scale", "Scale", "Value shown = raw / scale + offset"),
                     ("offset", "Offset", "Added after the scale, e.g. -40 for temperatures")),
        "inputs": (("source", "Source", "What the lamp or switch comes from"),
                   ("bit", "Bit", "0-7 = bit of the CAN byte, 8 = wired input"),
                   ("can_id", "CAN ID (hex)", "The CAN message it is in (0 = none)")),
    }
    VEHICLE_COLUMN_INDEX = {"channels": {name: index for index, name in enumerate(VEHICLE_CHANNEL_COLUMNS)},
                            "inputs": {name: index for index, name in enumerate(VEHICLE_INPUT_COLUMNS)},
                            "sensors": {name: index for index, name in enumerate(VEHICLE_SENSOR_COLUMNS)}}

    # lines shown but not editable: they depend on the IC7 hardware, so they stay as the file has them
    VEHICLE_LOCKED = {("inputs", "1"): "Locked: ignition is set by the IC7 hardware, not by the car."}

    # names of the standard setups in the dash's menu; a changed one is better off with its own name
    VEHICLE_STANDARD_NAMES = ("Lotus Elise S1", "Lotus Elise S2 '01", "Lotus Elise S2 '05", "Lotus Elise S2 '08", "Lotus Elise S3",
                              "VX220", "Motec", "Emerald", "Hondata", "Doctronic")
    # every setup read from an IC7 is also kept here: the IC7 itself only keeps one earlier setup
    VEHICLE_COPIES = CONFIG_DIR / "vehicle_setups"

    # NTC sources (resistance senders): the IC7 reads them only on water temp, oil temp, oil pressure and fuel
    # (lines 3-6), and turns the resistance into a value with one of 6 sensor curves (low_byte = sensor1-6).
    # Scale and offset are not used for them. ntc5 is not read.
    VEHICLE_NTC_SOURCES = ("ntc4", "ntc6", "ntc7", "ntc8")
    VEHICLE_NTC_LINES = ("3", "4", "5", "6")
    VEHICLE_SENSOR_CURVES = tuple(f"sensor{number}" for number in range(1, 7))
    VEHICLE_PLAIN_CHANNEL_SOURCES = [source for source in VEHICLE_CHANNEL_SOURCES if not source.startswith(("ntc", "sensor"))]
    VEHICLE_HINTS = {name: help_text for name, _label, help_text in VEHICLE_FIELDS["channels"]}

    def describe_source(source):
        """Plain words for a source code: can1_5 = CAN1 byte 5."""
        if source in ("", "0"):
            return "off"
        if re.fullmatch(r"can\d_\d", source):
            return f"CAN{source[3]} byte {source[5]}"
        words = {"ana": "analogue input", "freq": "frequency input", "ntc": "sender on NTC",
                 "sensor": "sensor curve", "in_": "wired input", "p1_": "plug P1 pin", "p2_": "plug P2 pin"}
        for prefix, word in words.items():
            if source.startswith(prefix):
                return f"{word} {source[len(prefix):]}"
        return source

    # ---------- the page: car card, buttons, then the lines on the left and the chosen line on the right ----------
    tab_veh.rowconfigure(0, weight=1)
    tab_veh.columnconfigure(0, weight=1)
    veh_page = tk.Frame(tab_veh, bg=WEB["bg"], padx=16, pady=12)
    veh_page.grid(row=0, column=0, sticky="nsew")
    veh_car = WebCard(veh_page)
    veh_car.pack(fill="x")
    veh_car.columnconfigure(0, weight=1)
    veh_car_name = web_label(veh_car, "No setup loaded", WEB_TITLE)
    veh_car_name.grid(row=0, column=0, sticky="w", padx=16, pady=(8, 0))
    veh_car_detail = web_label(veh_car, "Read it from the IC7 or open a saved file. Park the car with the ignition on.", WEB_SMALL, "muted")
    veh_car_detail.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 8))
    veh_status = web_label(veh_car, "", WEB_FONT, "muted")
    veh_status.grid(row=0, column=1, rowspan=2, sticky="e", padx=16)

    veh_bar = tk.Frame(veh_page, bg=WEB["bg"])
    veh_bar.pack(fill="x", pady=(8, 10))
    veh_read_btn = WebButton(veh_bar, "READ FROM IC7")
    veh_open_btn = WebButton(veh_bar, "OPEN FILE")
    veh_save_btn = WebButton(veh_bar, "SAVE FILE")
    for veh_place, veh_button in enumerate((veh_read_btn, veh_open_btn, veh_save_btn)):
        veh_bar.columnconfigure(veh_place, weight=1, uniform="buttons")
        veh_button.grid(row=0, column=veh_place, sticky="ew", padx=(0 if veh_place == 0 else 4, 0 if veh_place == 2 else 4))

    veh_body = tk.Frame(veh_page, bg=WEB["bg"])
    veh_body.pack(fill="both", expand=True)
    veh_body.columnconfigure(1, weight=1)
    veh_body.rowconfigure(0, weight=1)
    veh_left = tk.Frame(veh_body, bg=WEB["bg"])
    veh_left.grid(row=0, column=0, sticky="ns", padx=(0, 18))
    veh_section = tk.StringVar(value="channels")
    veh_switch = tk.Frame(veh_left, bg=WEB["bg"])
    veh_switch.pack(fill="x", pady=(0, 6))
    veh_tabs = {}
    for veh_tab_name in ("channels", "inputs", "sensors", "car"):
        veh_tabs[veh_tab_name] = WebButton(veh_switch, veh_tab_name.upper(), lambda n=veh_tab_name: veh_section.set(n), tall=0.85)
        veh_tabs[veh_tab_name].pack(side="left", fill="x", expand=True, padx=(0, 0 if veh_tab_name == "car" else 6))
        veh_tabs[veh_tab_name].configure(state="disabled")   # until a setup is loaded (sensors: only if the file has curves)
    tk.Frame(veh_left, bg=WEB["bg"], width=WEB_FONT.measure("0") * 35, height=1).pack()   # the list's width
    veh_list_frame = tk.Frame(veh_left, bg=WEB["bg"])
    veh_list_frame.pack(fill="both", expand=True)
    veh_list = WebList(veh_list_frame, lambda line: veh_show_line(line))
    veh_list_bar = ttk.Scrollbar(veh_list_frame, orient="vertical", command=veh_list.yview)
    veh_list.configure(yscrollcommand=veh_list_bar.set)
    veh_list_bar.pack(side="right", fill="y", padx=(4, 0))
    veh_list.pack(side="left", fill="both", expand=True)

    veh_right = tk.Frame(veh_body, bg=WEB["bg"])
    veh_right.grid(row=0, column=1, sticky="nsew")
    veh_actions = tk.Frame(veh_right, bg=WEB["bg"])
    veh_actions.pack(side="bottom", fill="x", pady=(6, 0))
    veh_restore_btn = WebButton(veh_actions, "RESTORE PREVIOUS", tall=1.15)
    veh_send_btn = WebButton(veh_actions, "SEND AND APPLY", primary=True, tall=1.15)
    for veh_place, veh_button in enumerate((veh_restore_btn, veh_send_btn)):
        veh_actions.columnconfigure(veh_place, weight=1, uniform="actions")
        veh_button.grid(row=0, column=veh_place, sticky="ew", padx=(0, 5) if veh_place == 0 else (5, 0))
    vehicle_buttons = [veh_read_btn, veh_open_btn, veh_save_btn, veh_send_btn, veh_restore_btn]
    veh_title_bar = tk.Frame(veh_right, bg=WEB["bg"])
    veh_title_bar.pack(fill="x", pady=(8, 4))
    veh_form_title = web_label(veh_title_bar, "", WEB_BOLD, "muted", "bg")
    veh_form_title.pack(side="left", padx=2)
    veh_back_btn = WebButton(veh_title_bar, "BACK", lambda: veh_back_to_channel(), font=WEB_SMALL, tall=0.8)
    veh_form_note = web_label(veh_right, "", WEB_FONT, "accent", "bg")
    veh_form_note.pack(side="bottom", fill="x", padx=2, pady=(4, 0))
    # the chosen line's fields scroll on their own (a scrollbar appears only when they don't all fit),
    # like the list of lines on the left
    veh_form_area = tk.Frame(veh_right, bg=WEB["bg"])
    veh_form_area.pack(fill="both", expand=True)
    veh_form_canvas = tk.Canvas(veh_form_area, bg=WEB["bg"], highlightthickness=0, bd=0, height=1)
    veh_form_bar = ttk.Scrollbar(veh_form_area, orient="vertical", command=veh_form_canvas.yview)
    veh_form_canvas.configure(yscrollcommand=veh_form_bar.set)
    veh_form_canvas.pack(side="left", fill="both", expand=True)
    veh_form = tk.Frame(veh_form_canvas, bg=WEB["bg"])
    veh_form_window = veh_form_canvas.create_window((0, 0), window=veh_form, anchor="nw")

    def veh_form_wheel(event):
        if veh_form.winfo_reqheight() > veh_form_canvas.winfo_height():
            up = getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4
            veh_form_canvas.yview_scroll(-2 if up else 2, "units")
        return "break"

    def veh_form_bind_wheel(widget):
        if not getattr(widget, "_veh_wheel", False):
            widget._veh_wheel = True
            for wheel_event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(wheel_event, veh_form_wheel, add="+")
        for child in widget.winfo_children():
            veh_form_bind_wheel(child)

    def veh_form_layout(_e=None):
        width, height = veh_form_canvas.winfo_width(), veh_form_canvas.winfo_height()
        veh_form_canvas.itemconfigure(veh_form_window, width=width)
        content = veh_form.winfo_reqheight()
        veh_form_canvas.configure(scrollregion=(0, 0, width, max(content, height)))
        if content > height + 1:
            if not veh_form_bar.winfo_ismapped():
                veh_form_bar.pack(side="right", fill="y", padx=(4, 0), before=veh_form_canvas)
        else:
            if veh_form_bar.winfo_ismapped():
                veh_form_bar.pack_forget()
            veh_form_canvas.yview_moveto(0)
        veh_form_bind_wheel(veh_form)
    veh_form.bind("<Configure>", veh_form_layout)
    veh_form_canvas.bind("<Configure>", veh_form_layout)
    veh_form_bind_wheel(veh_form_canvas)

    # ---------- the car card and the change count ----------
    veh_name, veh_can1, veh_can2, veh_s1 = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar(value="off")

    def veh_head_values():
        return {"name": veh_name.get().strip() or "Current", "can1": veh_can1.get(), "can2": veh_can2.get(), "s1": veh_s1.get()}

    def veh_changes():
        changed = sum(columns != veh["loaded"].get(key) for key, columns in veh["rows"].items())
        head, loaded = veh_head_values(), veh["head_loaded"] or veh_head_values()
        return changed + sum(head[key] != loaded[key] for key in head)

    def veh_snapshot():
        """Every value as it is now, to compare with what is safe on the IC7 or in a file."""
        return {**{("head", key): value for key, value in veh_head_values().items()},
                **{key: list(columns) for key, columns in veh["rows"].items()}}

    def veh_unsaved():
        """'You have 3 changes that are not …' when something would be lost, else ''."""
        if veh["safe"] is None:
            return ""
        now = veh_snapshot()
        count = sum(now.get(key) != value for key, value in veh["safe"].items())
        return (f"You have {count} change{'' if count == 1 else 's'} that {'is' if count == 1 else 'are'} "
                "not on the IC7 or saved to a file.") if count else ""

    def veh_may_replace(action):
        """Ask before unsaved changes are replaced (No is the default); no question when nothing would be lost."""
        unsaved = veh_unsaved()
        return not unsaved or messagebox.askyesno(APP_NAME, f"{unsaved}\n\n{action} will replace them. Carry on?",
                                                  default="no", icon="warning", parent=root)

    def veh_suggest_name():
        """A standard setup that has been changed: offer it its own name (once; No keeps the standard name)."""
        head = veh_head_values()
        if veh["keep_name"] or head["name"] not in VEHICLE_STANDARD_NAMES or not veh["head_loaded"]:
            return
        if veh["rows"] == veh["loaded"] and all(head[key] == veh["head_loaded"][key] for key in ("can1", "can2", "s1")):
            return
        own_name = f"{head['name']} custom"
        if messagebox.askyesno(APP_NAME, f"This is no longer the standard {head['name']} setup.\n\nName it '{own_name}'? "
                                         "The dash then shows it under that name. You can type another name in CAR.", parent=root):
            veh_name.set(own_name)
        else:
            veh["keep_name"] = True

    def veh_keep_copy(text, name):
        """A dated copy of what was read, unless the newest copy is the same. Never stops the reading."""
        try:
            VEHICLE_COPIES.mkdir(parents=True, exist_ok=True)
            copies = sorted(VEHICLE_COPIES.glob("*.txt"))
            if copies and copies[-1].read_text(encoding="utf-8") == text:
                return
            words = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:40] or "setup"
            path = VEHICLE_COPIES / f"{datetime.now():%Y-%m-%d_%H%M%S}_{words}.txt"
            path.write_text(text, encoding="utf-8")
            log(f"A copy of this setup is kept in {path}")
        except OSError as error:
            log(f"Could not keep a copy of this setup: {error}")

    def veh_say(text, tone="muted"):
        veh["status_tone"] = tone
        veh_status.configure(text=text, fg=WEB[tone])

    def veh_refresh():
        """The car card, the change count, the list and the amber outlines, from the values as they are now."""
        if veh["file"] is None:
            return
        head = veh_head_values()
        veh_car_name.configure(text=head["name"])
        veh_car_detail.configure(text=f"CAN1 {head['can1']} kbit/s  ·  CAN2 {head['can2']} kbit/s  ·  S1 speed relay {head['s1']}")
        changes = veh_changes()
        words = f"{changes} change{'' if changes == 1 else 's'}"
        if not veh["on_ic7"]:
            veh_say(f"{veh['source']}" + (f" + {words}" if changes else "") + ", not on the IC7 yet", "accent")
        elif changes:
            veh_say(f"{words}, not on the IC7 yet", "accent")
        else:
            veh_say("Same as on the IC7", "ok")
        section = veh["section"]
        veh_list.show(car_items(head) if section == "car" else
                      [list_item(section, columns) for (row_section, _line), columns in veh["rows"].items() if row_section == section],
                      veh["line"])
        if veh["form"] == "car":
            for name, (_variable, row) in veh["fields"].items():
                row.mark(head[name] != veh["head_loaded"][name])
        elif veh["line"] is not None:
            key, index = (section, veh["line"]), VEHICLE_COLUMN_INDEX[section]
            rows = {}
            for name, (_variable, row) in veh["fields"].items():   # a curve point has 2 fields on one row
                rows[row] = rows.get(row, False) or veh["rows"][key][index[name]] != veh["loaded"][key][index[name]]
            for row, changed in rows.items():
                row.mark(changed)

    def car_items(head):
        """The car page's own 4 lines for the list: a click puts the cursor in that setting."""
        return [{"line": str(number), "name": title, "note": head[name], "changed": head[name] != veh["head_loaded"][name]}
                for number, (name, title) in enumerate((("name", "name"), ("can1", "CAN1 speed"), ("can2", "CAN2 speed"), ("s1", "S1 speed relay")), start=1)]

    def list_item(section, columns):
        if (section, columns[0]) in VEHICLE_LOCKED:
            note = "locked"
        elif section == "sensors":
            used = curve_users(columns[0])
            note = "not set" if not curve_usable(columns) else ", ".join(used).replace("_", " ") if used else columns[2]
        else:
            note = describe_source(columns[2])
        return {"line": columns[0], "name": columns[1].replace("_", " "), "note": note,
                "changed": columns != veh["loaded"].get((section, columns[0]))}

    # ---------- sensor curves ----------
    def curve_usable(columns):
        """3 different resistances above 0 make a curve; the dash's unused curves are all 10 ohms."""
        try:
            resistances = [float(value) for value in columns[3:6]]
        except ValueError:
            return False
        return min(resistances) > 0 and len(set(resistances)) == 3

    def curve_users(curve):
        """Channels that read a resistance sender with this curve, e.g. ['oil_temp']."""
        index = VEHICLE_COLUMN_INDEX["channels"]
        return [columns[1] for (section, _line), columns in veh["rows"].items()
                if section == "channels" and columns[index["source"]] in VEHICLE_NTC_SOURCES
                and columns[index["low_byte"]] == f"sensor{curve}"]

    def describe_curve(curve):
        """'linear:  10 Ω = 0,  95 Ω = 5,  180 Ω = 10' for sensor2 (from the file's [sensors] section)."""
        columns = veh["rows"].get(("sensors", curve.replace("sensor", "")))
        if not columns:
            return describe_source(curve)
        if not curve_usable(columns):
            return "This curve is not set yet"
        return f"{columns[2]}:  " + ",  ".join(f"{columns[point]} Ω = {columns[point + 3]}" for point in (3, 4, 5))

    def curve_choice(curve):
        """'sensor2  VDO_oil_pressure' in the box; only the first word goes in the file."""
        columns = veh["rows"].get(("sensors", curve.replace("sensor", "")))
        return f"{curve}  {columns[1]}" if columns else curve

    # ---------- the form on the right ----------
    def veh_new_form(form):
        for widget in veh_form.winfo_children():
            widget.destroy()
        veh["form"], veh["fields"], veh["edit_curve_button"] = form, {}, None
        veh_form_canvas.yview_moveto(0)
        veh_form_note.configure(text="")
        veh_back_btn.pack_forget()
        for name, button in veh_tabs.items():
            button.configure(lit=form == name)

    def veh_row(title, hint):
        row = WebRow(veh_form, title, hint)
        row.pack(fill="x", pady=2)
        return row

    def veh_build_form(section):
        veh_new_form(section)
        if section == "sensors":
            veh_build_curve_form()
            return
        for name, label, help_text in VEHICLE_FIELDS[section]:
            variable = tk.StringVar()
            row = veh_row(label, help_text)
            if name == "low_byte":   # shown only for an NTC source (veh_channel_rules)
                jump = WebButton(row, "EDIT CURVE", veh_edit_curve, font=WEB_SMALL, tall=0.9, background="panel")
                jump.grid(row=0, column=1, rowspan=2, padx=(0, 10))
                veh["edit_curve_button"] = jump
            if name in ("source", "low_byte", "bit"):
                choices = (VEHICLE_INPUT_BITS if name == "bit" else
                           VEHICLE_CHANNEL_SOURCES if section == "channels" else VEHICLE_INPUT_SOURCES)
                row.choice(variable, choices, 18, lambda n=name: veh_store(n))
            else:
                row.entry(variable, 20)
                variable.trace_add("write", lambda *_a, n=name: veh_store(n))
            veh["fields"][name] = (variable, row)

    def veh_build_curve_form():
        """A curve: its name, its type and 3 points (at this resistance the dash shows this value)."""
        name_variable, type_variable = tk.StringVar(), tk.StringVar()
        row = veh_row("Name", "One word, shown in the lists (use _ for a space)")
        row.entry(name_variable, 20)
        name_variable.trace_add("write", lambda *_a: veh_store("name"))
        veh["fields"]["name"] = (name_variable, row)
        row = veh_row("Type", "ntc = temperature sender (curved), linear = straight lines between the points")
        row.choice(type_variable, ("ntc", "linear"), 18, lambda: veh_store("type"))
        veh["fields"]["type"] = (type_variable, row)
        for point, names in enumerate((("r_low", "value_low"), ("r_mid", "value_mid"), ("r_high", "value_high")), start=1):
            row = veh_row(f"Point {point}", "Sender resistance in ohms, then what the dash shows")
            for name in names:
                if name.startswith("value"):
                    web_label(row.holder, "Ω  =").pack(side="left", padx=8)
                variable = tk.StringVar()
                row.entry(variable, 9)
                variable.trace_add("write", lambda *_a, n=name: veh_store(n))
                veh["fields"][name] = (variable, row)
        if veh.get("came_from"):   # after Edit curve: one press back to that channel
            veh_back_btn.configure(text="BACK TO " + veh["came_from"][1].replace("_", " ").upper(),
                                   width=WEB_SMALL.measure("BACK TO " + veh["came_from"][1].upper()) + 34)
            veh_back_btn.pack(side="right")

    def veh_show_car():
        """Name, CAN speeds and the S1 relay: the settings for the whole car."""
        veh_new_form("car")
        veh["line"] = None
        veh_form_title.configure(text="CAR AND CAN SPEEDS")
        row = veh_row("Name", "Shown on the dash's Config page (Settings > Config)")
        row.entry(veh_name, 20)
        veh["fields"]["name"] = (veh_name, row)
        for name, title, hint, variable, choices in (
                ("can1", "CAN1 speed", "kbit/s, the car's own CAN bus", veh_can1, VEHICLE_CAN_SPEEDS),
                ("can2", "CAN2 speed", "kbit/s, the second CAN bus", veh_can2, VEHICLE_CAN_SPEEDS),
                ("s1", "Lotus S1 VR speed relay", "On only for a Lotus S1 with the VR speed sensor (output 1)", veh_s1, ("off", "on"))):
            row = veh_row(title, hint)
            row.choice(variable, choices, 18, veh_refresh)
            veh["fields"][name] = (variable, row)
        veh_refresh()

    veh_name.trace_add("write", lambda *_a: None if veh["filling"] else veh_refresh())

    def veh_show_list(keep_line=None):
        keep_line = veh.pop("jump_line", None) or keep_line   # Edit curve / Back: the line to open
        section = veh["section"] = veh_section.get()
        if section == "car":
            veh_show_car()
            return
        keep_line = keep_line or veh["last_line"].get(section)   # each page comes back to the line it was on
        lines = [key[1] for key in veh["rows"] if key[0] == section]
        if lines:
            line = keep_line if keep_line in lines else lines[0]
            veh["form"] = None
            veh_show_line(line)
            veh_list.see(lines.index(line))

    def veh_show_line(line):
        section = veh["section"]
        if section == "car":
            veh["fields"][("name", "can1", "can2", "s1")[int(line) - 1]][1].entries[0][0].focus_set()
            return
        veh["line"] = veh["last_line"][section] = line
        if veh["form"] != section:
            veh_build_form(section)
        columns = veh["rows"][(section, line)]
        index = VEHICLE_COLUMN_INDEX[section]
        kind = {"channels": "CHANNEL", "inputs": "INPUT", "sensors": "SENSOR CURVE"}[section]
        used = curve_users(line) if section == "sensors" else []
        veh_form_title.configure(text=f"{columns[1].replace('_', ' ').upper()}  ·  {kind} {line}"
                                      + (f"  ·  USED BY {', '.join(used).replace('_', ' ').upper()}" if used else ""))
        locked = VEHICLE_LOCKED.get((section, line))
        veh["filling"] = True
        for name, (variable, row) in veh["fields"].items():
            value = columns[index[name]]
            if name == "can_id":   # edited as hex digits: 0x400 shows as 400
                value = value[2:] if value.lower().startswith("0x") else value
            elif name == "low_byte" and value in VEHICLE_SENSOR_CURVES:
                value = curve_choice(value)
            variable.set(value)
            if name == "source":
                words = describe_source(value)
                row.say(meaning=words[:1].upper() + words[1:])
            row.enable(not locked)
        veh["filling"] = False
        veh_form_note.configure(text=locked or "")
        if section == "channels":
            veh_channel_rules(line, columns)
        elif section == "inputs" and not locked:
            veh_input_rules(columns)
        elif section == "sensors" and not curve_usable(columns):
            veh_form_note.configure(text="Not a usable curve yet: give 3 different resistances above 0.")
        veh_refresh()

    def veh_channel_rules(line, columns):
        """An NTC source turns Low byte into Sensor curve and switches scale/offset off; NTC is only offered on 3-6."""
        index = VEHICLE_COLUMN_INDEX["channels"]
        source, low_byte = columns[index["source"]], columns[index["low_byte"]]
        ntc, can = source in VEHICLE_NTC_SOURCES, source.startswith("can")
        source_row, low_row, can_row = (veh["fields"][name][1] for name in ("source", "low_byte", "can_id"))
        source_row.entries[0][0].configure(values=VEHICLE_PLAIN_CHANNEL_SOURCES + (list(VEHICLE_NTC_SOURCES) if line in VEHICLE_NTC_LINES else []))
        low_row.entries[0][0].configure(values=[curve_choice(curve) for curve in VEHICLE_SENSOR_CURVES] if ntc else VEHICLE_PLAIN_CHANNEL_SOURCES)
        low_row.enable(ntc or can)
        low_row.say(title="Sensor curve" if ntc else "Low byte", hint=VEHICLE_HINTS["low_byte"] if can else "Only for a CAN source",
                    meaning=describe_curve(low_byte) if ntc else describe_source(low_byte) if can and low_byte != "0" else "")
        can_row.enable(can)   # a CAN ID only means something for a CAN source
        can_row.say(hint=VEHICLE_HINTS["can_id"] if can else "Only for a CAN source")
        if ntc and veh["rows"].get(("sensors", "1")):   # the file has curves to go to
            veh["edit_curve_button"].grid()
        else:
            veh["edit_curve_button"].grid_remove()
        for name in ("scale", "offset"):
            row = veh["fields"][name][1]
            row.enable(not ntc)
            row.say(hint="Not used: the sensor curve gives the value" if ntc else VEHICLE_HINTS[name])

    def veh_edit_curve():
        """From an NTC channel to its sensor curve (Back returns to the channel)."""
        line = veh["line"]
        columns = veh["rows"][("channels", line)]
        veh["came_from"] = (line, columns[1])
        veh["jump_line"] = columns[VEHICLE_COLUMN_INDEX["channels"]["low_byte"]].replace("sensor", "")
        veh_section.set("sensors")

    def veh_back_to_channel():
        line, _name = veh.pop("came_from")
        veh["jump_line"] = line
        veh_section.set("channels")

    def veh_input_rules(columns):
        """A wired (non-CAN) input has no CAN ID and always bit 8; a CAN input picks bit 0-7."""
        can = columns[VEHICLE_COLUMN_INDEX["inputs"]["source"]].startswith("can")
        bit_row, can_row = veh["fields"]["bit"][1], veh["fields"]["can_id"][1]
        bit_row.entries[0][0].configure(values=VEHICLE_INPUT_BITS[:8] if can else VEHICLE_INPUT_BITS)
        bit_row.enable(can)
        bit_row.say(hint="Bit of the CAN byte (0-7)" if can else "8 = wired input (fixed)")
        can_row.enable(can)
        can_row.say(hint="The CAN message it is in" if can else "Only for a CAN source")

    def veh_store(name):
        """A field changed: check it and keep it in the line's values (bad text is shown, not kept)."""
        if veh["filling"] or veh["line"] is None or (veh["section"], veh["line"]) in VEHICLE_LOCKED:
            return
        section, line = veh["section"], veh["line"]
        text = veh["fields"][name][0].get().strip()
        if section == "sensors" and name == "name":
            if not re.fullmatch(r"[A-Za-z0-9_\-]{1,17}", text):
                veh_form_note.configure(text="A curve name is one word: letters, digits, _ or - (up to 17) — not kept yet.")
                return
        elif name in ("scale", "offset") or (section == "sensors" and name != "type"):
            try:
                number = float(text)
            except ValueError:
                what = "A resistance" if name.startswith("r_") else "A value" if name.startswith("value") else name.capitalize()
                veh_form_note.configure(text=f"{what} must be a number — not kept yet.")
                return
            if name.startswith("r_") and number <= 0:
                veh_form_note.configure(text="A resistance must be above 0 — not kept yet.")
                return
        elif name == "can_id":
            digits = text[2:] if text.lower().startswith("0x") else text
            if not re.fullmatch(r"[0-9A-Fa-f]{1,8}", digits):
                veh_form_note.configure(text="CAN ID in hex, e.g. 4A0 (0 = none) — not kept yet.")
                return
            number = int(digits, 16)
            text = "0" if number == 0 else f"0x{number:03X}"   # the IC7's own style
        elif name == "low_byte":
            text = text.split()[0]   # 'sensor2  VDO_oil_pressure'
        veh_form_note.configure(text="")
        columns = veh["rows"][(section, line)]
        index = VEHICLE_COLUMN_INDEX[section]
        columns[index[name]] = text
        if section == "sensors" and not curve_usable(columns):
            veh_form_note.configure(text="Not a usable curve yet: give 3 different resistances above 0.")
        if section == "channels" and name == "source":   # switching to/from an NTC sender: fit the low byte to it
            if text in VEHICLE_NTC_SOURCES and columns[index["low_byte"]] not in VEHICLE_SENSOR_CURVES:
                columns[index["low_byte"]] = "sensor1"
            elif text not in VEHICLE_NTC_SOURCES and (not text.startswith("can") or columns[index["low_byte"]] in VEHICLE_SENSOR_CURVES):
                columns[index["low_byte"]] = "0"
            if not text.startswith("can"):
                columns[index["can_id"]] = "0"
            if text in VEHICLE_NTC_SOURCES:   # the curve gives the value: scale 1, offset 0
                columns[index["scale"]], columns[index["offset"]] = "1", "0"
        if section == "inputs" and name == "source":   # wired: bit 8, no CAN ID; CAN: a bit 0-7
            if not text.startswith("can"):
                columns[index["bit"]], columns[index["can_id"]] = "8", "0"
            elif columns[index["bit"]] == "8":
                columns[index["bit"]] = "0"
        if name in ("source", "low_byte"):
            veh_show_line(line)
        else:
            veh_refresh()

    def veh_section_changed(*_args):
        if not veh["rows"]:
            return
        if veh.get("jump_line") is None:   # switched by hand, not by Edit curve / Back
            veh.pop("came_from", None)
        veh_show_list()

    veh_section.trace_add("write", veh_section_changed)

    def veh_fill(vehicle_file, where, on_ic7=False):
        veh["file"], veh["source"], veh["on_ic7"] = vehicle_file, where, on_ic7
        veh["filling"] = True
        veh_name.set(vehicle_file.setting("name", ""))
        veh_can1.set(vehicle_file.setting("can1_speed", "500"))
        veh_can2.set(vehicle_file.setting("can2_speed", "500"))
        veh_s1.set("on" if vehicle_file.setting("s1_vr_relay", "0") == "1" else "off")
        veh["filling"] = False
        veh["head_loaded"] = veh_head_values()
        veh["rows"], veh["loaded"] = {}, {}
        has_sensors = bool(vehicle_file.rows("sensors"))
        for section in ("channels", "inputs", "sensors"):
            for columns in vehicle_file.rows(section):
                if section == "sensors" and len(columns) == 7:   # IC7 without curve names or types
                    columns = [columns[0], f"curve_{columns[0]}", "ntc"] + columns[1:]
                elif section == "sensors" and len(columns) == 8:   # IC7 with names, without types
                    columns = columns[:2] + ["ntc"] + columns[2:]
                veh["rows"][(section, columns[0])] = [str(value) for value in columns]
                veh["loaded"][(section, columns[0])] = [str(value) for value in columns]
        for name, button in veh_tabs.items():
            button.configure(state="normal" if name != "sensors" or has_sensors else "disabled")
        veh["safe"], veh["keep_name"] = veh_snapshot(), False
        if not has_sensors and veh_section.get() == "sensors":
            veh_section.set("channels")
        veh_show_list()

    def veh_collect():
        """The header and line values written back into the file's own lines."""
        vehicle_file = veh["file"]
        if vehicle_file is None:
            raise ValueError("Read a setup from the IC7 or open a file first.")
        head = veh_head_values()
        vehicle_file.set_setting("name", head["name"])
        vehicle_file.set_setting("can1_speed", head["can1"], "kbit/s: 250, 500 or 1000")
        vehicle_file.set_setting("can2_speed", head["can2"], "kbit/s: 250, 500 or 1000")
        vehicle_file.set_setting("s1_vr_relay", "1" if head["s1"] == "on" else "0", "1 = Lotus S1 VR speed relay on (output 1)")
        for (section, _line), columns in veh["rows"].items():
            vehicle_file.set_row(section, columns)
        return vehicle_file

    veh_tabs["channels"].configure(lit=True)

    def veh_read():
        if not veh_may_replace("Reading from the IC7"):
            return

        def worker():
            status, data = vehicle_request(HOST, "GET", "/vehicle")
            if status == 404:
                raise RuntimeError("This IC7 has no vehicle file over Wi-Fi yet (needs firmware 6.14 or later).")
            if status != 200:
                raise RuntimeError(f"Could not read the vehicle setup from the IC7 at {HOST}.")
            text = data.decode("utf-8", errors="replace")
            vehicle_file = VehicleFile.read_ok(text)
            veh_keep_copy(text, vehicle_file.setting("name", ""))
            ui(veh_fill, vehicle_file, "the IC7", True)
            log(f"Done — vehicle setup read from the IC7: {vehicle_file.setting('name', '?')}")
        start(worker)

    def veh_open():
        if not veh_may_replace("Opening a file"):
            return
        folder = veh["folder"] or (str(VEHICLE_COPIES) if VEHICLE_COPIES.is_dir() else "")   # the kept copies first
        path = filedialog.askopenfilename(parent=root, title="Open a vehicle setup", **({"initialdir": folder} if folder else {}),
                                          filetypes=[("Vehicle setup", "*.txt"), ("All files", "*")])
        if not path:
            return
        veh["folder"] = os.path.dirname(path)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                veh_fill(VehicleFile.read_ok(handle.read()), os.path.basename(path))
        except (OSError, ValueError) as error:
            messagebox.showerror(APP_NAME, str(error), parent=root)

    def veh_save():
        if veh["file"] is not None:
            veh_suggest_name()
        try:
            text = veh_collect().text()
        except ValueError as error:
            messagebox.showerror(APP_NAME, str(error), parent=root)
            return
        suggested = "vehicle_" + re.sub(r"[^A-Za-z0-9]+", "_", veh_name.get().strip() or "setup") + ".txt"
        path = filedialog.asksaveasfilename(parent=root, title="Save the vehicle setup", initialfile=suggested,
                                            defaultextension=".txt", filetypes=[("Vehicle setup", "*.txt")])
        if path:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            veh["safe"], veh["folder"] = veh_snapshot(), os.path.dirname(path)
            log(f"Done — vehicle setup saved to {path}")

    def veh_wait_apply():
        """Poll GET /vehicle/apply until the dash has taken the setup (it reports back in a few seconds)."""
        deadline = time.time() + 70
        while time.time() < deadline:
            time.sleep(1)
            reply = vehicle_json(HOST, "GET", "/vehicle/apply", timeout=5)
            if reply.get("state") == "running":
                continue
            if reply.get("state") == "done":
                log(f"Done — {reply.get('message', 'setup applied')}")
                ui(veh_say, reply.get("message", "Applied on the dash."), "ok")
                return
            raise RuntimeError(reply.get("message") or reply.get("error") or "The dash did not apply the setup.")
        raise RuntimeError("The dash did not report back within a minute.")

    def veh_mark_sent(sent_rows, sent_head, sent_safe):
        """What was sent is the new starting point: the change marks go (edits made while sending stay marked)."""
        veh["loaded"], veh["head_loaded"], veh["on_ic7"], veh["source"] = sent_rows, sent_head, True, "the IC7"
        veh["safe"] = sent_safe
        message, tone = veh_status.cget("text"), veh["status_tone"]
        veh_refresh()
        if not veh_changes():
            veh_say(message, tone)

    def veh_send():
        if veh["file"] is not None:
            veh_suggest_name()
        try:
            text = veh_collect().text()
        except ValueError as error:
            messagebox.showerror(APP_NAME, str(error), parent=root)
            return
        if not messagebox.askyesno(APP_NAME, "Send this setup to the IC7 and apply it on the dash?\n\n"
                                             "The IC7 checks every line first and keeps the current setup for "
                                             "'Restore previous'.", parent=root):
            return

        sent_rows = {key: list(columns) for key, columns in veh["rows"].items()}
        sent_head, sent_safe = veh_head_values(), veh_snapshot()

        def worker():
            reply = vehicle_json(HOST, "POST", "/vehicle", text.encode("utf-8"))
            if not reply.get("ok"):
                problems = reply.get("problems") or [reply.get("error", "refused")]
                for problem in problems:
                    log(f"  problem: {problem}")
                raise RuntimeError("The IC7 did not save the setup:\n\n" + "\n".join(problems))
            log(f"Uploaded — vehicle setup '{reply.get('name')}' saved on the IC7.")
            ui(veh_say, "Saved on the IC7, applying on the dash…", "muted")
            reply = vehicle_json(HOST, "POST", "/vehicle/apply")
            if not reply.get("ok"):
                raise RuntimeError("Saved on the IC7, but the dash did not take it yet: " + reply.get("error", "apply refused")
                                   + "\n\nPress Send and apply again to retry.")
            log("Sending the setup to the dash (CAN bus and front lamps)…")
            veh_wait_apply()
            ui(veh_mark_sent, sent_rows, sent_head, sent_safe)
        start(worker)

    def veh_restore():
        info = vehicle_json(HOST, "GET", "/vehicle/info", timeout=5)
        backup = info.get("backup") if info.get("ok") is not False else ""
        if not backup:
            messagebox.showinfo(APP_NAME, "The IC7 has no earlier setup to restore.", parent=root)
            return
        unsaved = veh_unsaved()
        if not messagebox.askyesno(APP_NAME, (f"{unsaved} Restoring will replace them.\n\n" if unsaved else "")
                                             + f"Put back the earlier setup '{backup}' and apply it on the dash?\n\n"
                                             f"(The current one, '{info.get('name', '?')}', becomes the one to restore.)", default="no" if unsaved else "yes", parent=root):
            return

        def worker():
            reply = vehicle_json(HOST, "POST", "/vehicle/restore")
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error", "Restore refused."))
            log(f"Restored '{reply.get('name')}' on the IC7.")
            reply = vehicle_json(HOST, "POST", "/vehicle/apply")
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error", "Apply refused."))
            veh_wait_apply()
            status, data = vehicle_request(HOST, "GET", "/vehicle")
            if status == 200:
                ui(veh_fill, VehicleFile.read_ok(data.decode("utf-8", errors="replace")), "the IC7", True)
        start(worker)

    veh_read_btn.configure(command=veh_read)
    veh_open_btn.configure(command=veh_open)
    veh_save_btn.configure(command=veh_save)
    veh_send_btn.configure(command=veh_send)
    veh_restore_btn.configure(command=veh_restore)

    # The tab is only for IC7 firmware that has the vehicle file (GET /vehicle/info answers): older firmware
    # never shows it. Checked each time a unit connects, so changing to an older unit hides it again.
    vehicle_support = {"ok": False}

    def vehicle_tab_state(enabled):
        if not vehicle_support["ok"]:
            if str(nb.select()) == str(page_veh):
                nb.select(tab_repo)
            nb.hide(page_veh)
        else:
            nb.tab(page_veh, state="normal" if enabled else "disabled")

    def vehicle_tab_probe():
        def worker():
            reply = vehicle_json(HOST, "GET", "/vehicle/info", timeout=4)
            vehicle_support["ok"] = reply.get("ok") is True
            ui(vehicle_tab_state, bool(mon.get("unit")) or debug["unlocked"])
        threading.Thread(target=worker, daemon=True).start()

    page_set, tab_set = tab_set, scroll_page(tab_set)   # page_set = the notebook page
    # ---------- IC7 Settings tab (the IC7's own system settings over Wi-Fi, firmware 6.13+) ----------
    # GET /settings lists every setting with its name, choices or limits, value and when it applies; the rows
    # are drawn from that list, so a setting added to the IC7 later appears here by itself. POST /settings takes
    # only the changed values: the IC7 checks them all first and saves them the way its own menu does.
    # GET /media/<file> and POST /update?name=<file> are the start-up pictures and video.
    ic7set = {"settings": [], "rows": {}, "blocks": {"main": [], "more": []}, "view": "main", "columns": 0,
              "info": {}, "images": {}, "loading": False, "job": False, "tone": "muted"}
    # The start-up pictures and video live on the Boot & Logo Screens tab (every firmware, over SSH): no
    # second copy here. Left empty so the code below has nothing to build.
    IC7_SETTINGS_MEDIA = ()
    IC7_SETTINGS_LEFT_OUT = ("CAN2",)        # groups not shown: the CAN2 speed belongs to the vehicle setup
    IC7_SETTINGS_PREVIEW = (340, 204)        # 800 x 480 dash

    tab_set.rowconfigure(0, weight=1)
    tab_set.columnconfigure(0, weight=1)
    ic7_page = tk.Frame(tab_set, bg=WEB["bg"], padx=16, pady=12)
    ic7_page.grid(row=0, column=0, sticky="nsew")
    ic7_head = WebCard(ic7_page)
    ic7_head.pack(fill="x")
    ic7_head.columnconfigure(0, weight=1)
    ic7_title = web_label(ic7_head, "IC7 settings", WEB_TITLE)
    ic7_title.grid(row=0, column=0, sticky="w", padx=16, pady=(8, 0))
    ic7_detail = web_label(ic7_head, "Park the car with the ignition on.", WEB_SMALL, "muted")
    ic7_detail.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 8))
    ic7_status = web_label(ic7_head, "", WEB_FONT, "muted")
    ic7_status.grid(row=0, column=1, rowspan=2, sticky="e", padx=16)

    ic7_switch = tk.Frame(ic7_page, bg=WEB["bg"])
    ic7_switch.pack(fill="x", pady=(8, 8))
    ic7_view_buttons = {}
    for ic7_view_name, ic7_view_text in (("main", "SETTINGS"), ("more", "MORE SETTINGS")):
        ic7_view_buttons[ic7_view_name] = WebButton(ic7_switch, ic7_view_text, lambda view=ic7_view_name: ic7_show_view(view), tall=0.85)
        ic7_view_buttons[ic7_view_name].pack(side="left", padx=(0, 6))
    ic7_view_buttons["main"].configure(lit=True)

    ic7_actions = tk.Frame(ic7_page, bg=WEB["bg"])
    ic7_actions.pack(side="bottom", fill="x", pady=(8, 0))
    ic7_reload_btn = WebButton(ic7_actions, "RELOAD FROM IC7", tall=1.15)
    ic7_save_btn = WebButton(ic7_actions, "SAVE TO IC7", primary=True, tall=1.15)
    ic7_save_btn.configure(state="disabled")
    for ic7_place, ic7_button in enumerate((ic7_reload_btn, ic7_save_btn)):
        ic7_actions.columnconfigure(ic7_place, weight=1, uniform="actions")
        ic7_button.grid(row=0, column=ic7_place, sticky="ew", padx=(0, 5) if ic7_place == 0 else (5, 0))

    # the settings scroll between the buttons, so Save is always in sight
    ic7_scroll = tk.Frame(ic7_page, bg=WEB["bg"])
    ic7_scroll.pack(fill="both", expand=True)
    ic7_canvas = tk.Canvas(ic7_scroll, bg=WEB["bg"], highlightthickness=0, width=1, height=360, yscrollincrement=24)
    ic7_bar = ttk.Scrollbar(ic7_scroll, orient="vertical", command=ic7_canvas.yview)
    ic7_canvas.configure(yscrollcommand=ic7_bar.set)
    ic7_bar.pack(side="right", fill="y", padx=(6, 0))
    ic7_canvas.pack(side="left", fill="both", expand=True)
    ic7_body = tk.Frame(ic7_canvas, bg=WEB["bg"])
    ic7_window = ic7_canvas.create_window((0, 0), window=ic7_body, anchor="nw")
    ic7_rows_frame = tk.Frame(ic7_body, bg=WEB["bg"])
    ic7_rows_frame.pack(fill="x")
    ic7_column_frames = [tk.Frame(ic7_rows_frame, bg=WEB["bg"]) for _column in range(3)]
    ic7_media_frame = tk.Frame(ic7_body, bg=WEB["bg"])

    def ic7_wheel(event):
        if ic7_body.winfo_reqheight() > ic7_canvas.winfo_height():
            ic7_canvas.yview_scroll(-2 if getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4 else 2, "units")
        return "break"   # also keeps the wheel from changing the list it happens to be over

    def ic7_bind_wheel(widget):
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(event, ic7_wheel)
        for child in widget.winfo_children():
            ic7_bind_wheel(child)

    def ic7_say(text, tone="muted"):
        ic7set["tone"] = tone
        ic7_status.configure(text=text, fg=WEB[tone])

    # ---------- values ----------
    def ic7_row_shown(setting_id):
        """The dash uses screen slots 1 to the number of driving screens; the others keep their screen, unseen."""
        slot = re.fullmatch(r"screen_(\d)", setting_id)
        if not slot or "screen_count" not in ic7set["rows"]:
            return True
        count = ic7_value("screen_count")
        return not isinstance(count, int) or int(slot.group(1)) <= count

    def ic7_value(setting_id):
        """The value as the IC7 wants it; None = not known yet, or a number that isn't allowed."""
        entry = ic7set["rows"][setting_id]
        if entry["values"] is not None:
            place = entry["field"].current()
            return entry["values"][place] if 0 <= place < len(entry["values"]) else None
        setting = entry["setting"]
        try:
            number = float(entry["variable"].get().strip().replace(",", "."))
            steps = (number - setting["min"]) / (setting.get("step") or 1)
        except ValueError:
            return None
        if not setting["min"] <= number <= setting["max"] or abs(steps - round(steps)) > 1e-6:
            return None
        return int(number) if number == int(number) else number

    def ic7_number_wrong(setting_id):
        return ic7set["rows"][setting_id]["values"] is None and ic7_value(setting_id) is None

    def ic7_changes():
        """{id: new value} for what differs from the IC7."""
        changes = {}
        for setting_id, entry in ic7set["rows"].items():
            value = ic7_value(setting_id)
            if value is not None and value != entry["setting"]["value"] and ic7_row_shown(setting_id):
                changes[setting_id] = value
        return changes

    def ic7_refresh():
        changes = ic7_changes()
        wrong = [entry["setting"]["label"] for setting_id, entry in ic7set["rows"].items() if ic7_number_wrong(setting_id)]
        for setting_id, entry in ic7set["rows"].items():
            entry["row"].mark(setting_id in changes or ic7_number_wrong(setting_id))
        ic7_save_btn.configure(state="normal" if changes and not wrong and not ic7set["job"] else "disabled")
        if not ic7set["rows"]:
            return
        if wrong:
            ic7_say(f"{wrong[0]}: not an allowed number", "bad")
        elif changes:
            in_view = {row_id for row_id, entry in ic7set["rows"].items() if entry["view"] == ic7set["view"]}
            elsewhere = sum(setting_id not in in_view for setting_id in changes)
            other = "More settings" if ic7set["view"] == "main" else "Settings"
            ic7_say(f"{len(changes)} change{'' if len(changes) == 1 else 's'}, not on the IC7 yet"
                    + (f" ({elsewhere} under {other})" if elsewhere else ""), "accent")
        else:
            ic7_say("Same as on the IC7", "ok")

    def ic7_edited(setting_id):
        if setting_id == "screen_count":
            ic7_flow()
        ic7_refresh()

    # ---------- drawing the rows ----------
    def ic7_add_row(setting, view):
        row = WebRow(ic7_rows_frame, setting["label"], "")
        variable, value = tk.StringVar(), setting["value"]
        hint = f"Applies {setting['apply']}" if setting.get("apply") else ""
        entry = {"setting": setting, "row": row, "variable": variable, "values": None, "view": view}
        if setting["kind"] == "choice":
            values = [choice["value"] for choice in setting["choices"]]
            labels = [str(choice["label"]) for choice in setting["choices"]]
            if value not in values:   # not read yet, or no longer offered (e.g. a screen since removed)
                values.insert(0, None)
                labels.insert(0, "(not known yet)" if value is None else f"{value} (not available)")
                place = 0
            else:
                place = values.index(value)
        else:
            step, unit = setting.get("step") or 1, setting.get("unit") or ""
            count = round((setting["max"] - setting["min"]) / step)
            values = labels = None
            if count <= 20:           # a short range is a list, as on the IC7's own page
                values = [setting["min"] + place * step for place in range(count + 1)]
                labels = [f"{number:g} {unit}".strip() for number in values]
                if value not in values:
                    values.insert(0, None)
                    labels.insert(0, "(not known yet)" if value is None else f"{value:g} {unit}".strip())
                    place = 0
                else:
                    place = values.index(value)
            else:
                hint = f"{setting['min']:g} to {setting['max']:g}{' ' + unit if unit else ''}. {hint}"
        if values is not None:
            entry["values"] = values
            width = max(12, max(WEB_FONT.measure(label) for label in labels) // WEB_FONT.measure("0") + 2)
            entry["field"] = row.choice(variable, labels, width, lambda: ic7_edited(setting["id"]))
            entry["field"].current(place)
        else:
            variable.set("" if value is None else f"{value:g}")
            entry["field"] = row.entry(variable, 10)
            variable.trace_add("write", lambda *_a: ic7_edited(setting["id"]) if setting["id"] in ic7set["rows"] else None)
        row.say(hint=hint)
        ic7set["rows"][setting["id"]] = entry
        ic7set["blocks"][view].append((row, setting["id"]))

    def ic7_fill(data, keep=None):
        """Draw the IC7's list. keep = {id: value} edits to put back on top (made while saving)."""
        top = ic7_canvas.yview()[0]
        ic7set["rows"].clear()
        for blocks in ic7set["blocks"].values():
            for widget, _setting_id in blocks:
                widget.destroy()
            blocks.clear()
        ic7set["settings"], ic7set["info"] = data["settings"], data.get("info") or {}
        groups = {"main": None, "more": None}
        for setting in ic7set["settings"]:
            group, view = setting.get("group", ""), "more" if setting.get("more") else "main"
            if group in IC7_SETTINGS_LEFT_OUT or setting.get("kind") not in ("choice", "number"):
                continue
            if group != groups[view]:
                groups[view] = group
                ic7set["blocks"][view].append((web_label(ic7_rows_frame, group.upper(), WEB_BOLD, "muted", "bg"), None))
            ic7_add_row(setting, view)
        for setting_id, value in (keep or {}).items():
            entry = ic7set["rows"].get(setting_id)
            if entry and entry["values"] is None:
                entry["variable"].set(f"{value:g}")
            elif entry and value in entry["values"]:
                entry["field"].current(entry["values"].index(value))
        info = ic7set["info"]
        ic7_title.configure(text=info.get("wifi") or "IC7 settings")
        facts = (("Software", "version"), ("serial", "serial"), ("hardware", "hardware"), ("vehicle", "vehicle_config"))
        ic7_detail.configure(text="  ·  ".join(f"{name} {info[key]}" for name, key in facts if info.get(key) not in (None, "")))
        if not ic7set["blocks"]["more"] and ic7set["view"] == "more":
            ic7_show_view("main")
        ic7_view_buttons["more"].configure(state="normal" if ic7set["blocks"]["more"] else "disabled")
        ic7_flow()
        ic7_bind_wheel(ic7_rows_frame)
        ic7_refresh()
        if data.get("locked"):
            ic7_say(data["locked"], "bad")
        root.update_idletasks()
        ic7_canvas.yview_moveto(top)

    def ic7_flow():
        """Share the rows over 1, 2 or 3 columns of about the same height; a heading stays with its first row."""
        columns = ic7set["columns"] or 1
        for blocks in ic7set["blocks"].values():
            for widget, _setting_id in blocks:
                widget.pack_forget()
        shown = [(widget, setting_id) for widget, setting_id in ic7set["blocks"][ic7set["view"]]
                 if setting_id is None or ic7_row_shown(setting_id)]
        groups = []               # [widgets that stay together, height]
        for place, (widget, setting_id) in enumerate(shown):
            height = widget.winfo_reqheight() + 8
            if place and shown[place - 1][1] is None:
                groups[-1][0].append(widget)
                groups[-1][1] += height
            else:
                groups.append([[widget], height])

        def share(limit):
            shares, used = [[]], 0
            for widgets, height in groups:
                if shares[-1] and used + height > limit:
                    shares.append([])
                    used = 0
                shares[-1] += widgets
                used += height
            return shares
        limit = sum(height for _widgets, height in groups) // columns
        while len(share(limit)) > columns:
            limit += 8
        shares = share(limit)
        headings = {widget for widget, setting_id in shown if setting_id is None}
        # a column that carries on a group (no heading of its own) starts one heading lower, so its first
        # row lines up with the first row beside it instead of sitting above it
        tops = [share_[0] for share_ in shares[:columns] if share_]
        heading_room = (max((w.winfo_reqheight() for w in tops if w in headings), default=0) + 10
                        if any(w in headings for w in tops) else 0)
        for place, frame in enumerate(ic7_column_frames):
            ic7_rows_frame.columnconfigure(place, weight=1 if place < columns else 0, uniform="columns" if place < columns else "")
            if place >= columns:
                frame.grid_forget()
                continue
            frame.grid(row=0, column=place, sticky="new", padx=(0 if place == 0 else 7, 0 if place == columns - 1 else 7))
            for spot, widget in enumerate(shares[place] if place < len(shares) else ()):
                top = heading_room if spot == 0 and widget not in headings else 0
                widget.pack(in_=frame, fill="x", pady=(6, 4) if widget in headings else (top, 8))
                widget.lift()
        if ic7set["view"] == "main":
            ic7_media_frame.pack(fill="x", pady=(10, 0))
        else:
            ic7_media_frame.pack_forget()
        for place, card in enumerate(ic7_media_cards.values()):
            card["card"].grid(row=1 + place // columns, column=place % columns, sticky="nsew", pady=(0, 8),
                              padx=(0 if place % columns == 0 else 7, 0 if place % columns == columns - 1 else 7))
        for place in range(3):
            ic7_media_frame.columnconfigure(place, weight=1 if place < columns else 0, uniform="columns" if place < columns else "")

    def ic7_show_view(view):
        ic7set["view"] = view
        for name, button in ic7_view_buttons.items():
            button.configure(lit=name == view)
        ic7_flow()
        ic7_refresh()
        ic7_canvas.yview_moveto(0)

    def ic7_resized(event):
        ic7_canvas.itemconfigure(ic7_window, width=event.width)
        columns = 3 if event.width >= 1500 else 2 if event.width >= 1000 else 1
        if columns != ic7set["columns"]:
            ic7set["columns"] = columns
            ic7_flow()

    ic7_canvas.bind("<Configure>", ic7_resized)
    ic7_body.bind("<Configure>", lambda _e: ic7_canvas.configure(
        scrollregion=(0, 0, ic7_body.winfo_width(), max(ic7_body.winfo_reqheight(), 1))))

    # ---------- start-up pictures and video ----------
    ic7_media_cards = {}
    ic7_media_link = web_label(ic7_media_frame, "Start-up pictures and video (boot logo, ignition-off logo, welcome "
                                                "video): on the Boot & Logo Screens tab  →", WEB_FONT, "accent", "bg")
    ic7_media_link.configure(cursor="hand2")
    ic7_media_link.bind("<Button-1>", lambda _e: nb.select(tab_assets))
    ic7_media_link.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))
    for ic7_file, ic7_name, ic7_hint, _kind, _limit in IC7_SETTINGS_MEDIA:
        ic7_card = WebCard(ic7_media_frame)
        web_label(ic7_card, ic7_name).pack(anchor="w", padx=16, pady=(8, 0))
        ic7_hint_label = web_label(ic7_card, ic7_hint, WEB_SMALL, "muted")
        ic7_hint_label.configure(width=1)
        ic7_hint_label.bind("<Configure>", lambda event: event.widget.configure(wraplength=max(120, event.width - 4)))
        ic7_hint_label.pack(fill="x", padx=16)
        ic7_box = tk.Frame(ic7_card, bg="#000000", width=IC7_SETTINGS_PREVIEW[0], height=IC7_SETTINGS_PREVIEW[1])
        ic7_box.pack(padx=16, pady=8)
        ic7_box.pack_propagate(False)
        ic7_picture = tk.Label(ic7_box, bg="#000000", fg=WEB["muted"], font=WEB_SMALL, text="")
        ic7_picture.pack(fill="both", expand=True)
        ic7_card_buttons = tk.Frame(ic7_card, bg=WEB["panel"])
        ic7_card_buttons.pack(fill="x", padx=16)
        ic7_choose = WebButton(ic7_card_buttons, "CHOOSE NEW FILE", lambda name=ic7_file: ic7_send_media(name), tall=0.85, background="panel")
        ic7_choose.pack(side="left", fill="x", expand=True)
        ic7_play = None
        if ic7_file.endswith(".mp4"):
            ic7_play = WebButton(ic7_card_buttons, "PLAY", lambda: ic7_play_video(), tall=0.85, background="panel")
            ic7_play.configure(state="disabled")
            ic7_play.pack(side="left", padx=(8, 0))
        ic7_note = web_label(ic7_card, "", WEB_SMALL, "muted")
        ic7_note.pack(fill="x", padx=16, pady=(4, 8))
        ic7_media_cards[ic7_file] = {"card": ic7_card, "picture": ic7_picture, "choose": ic7_choose, "play": ic7_play, "note": ic7_note}

    def ic7_play_video():
        """Tk can't play video, so the browser does."""
        import webbrowser
        webbrowser.open(f"http://{HOST}/media/welcome.mp4")

    def ic7_media_show(name, status, data, still):
        """The file now on the IC7: the picture itself, or a still from the video."""
        card = ic7_media_cards[name]
        image = make_preview(still, *IC7_SETTINGS_PREVIEW) if still else None
        ic7set["images"][name] = image   # Tk needs the reference kept
        text = ("No answer from the IC7" if status == 0 else "None on this IC7" if status != 200 else
                "" if image else f"On the IC7 ({len(data) / 1024:.0f} KB), no preview here")
        card["picture"].configure(image=image or "", text=text)
        if card["play"]:
            card["play"].configure(state="normal" if status == 200 else "disabled")

    def ic7_video_still(data):
        """One frame of the video as PNG bytes, if ffmpeg is there."""
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return None
        handle, path = tempfile.mkstemp(suffix=".mp4")
        try:
            with os.fdopen(handle, "wb") as video:
                video.write(data)
            for seconds in ("1", "0"):   # a very short video has nothing at 1 s
                result = subprocess.run([ffmpeg, "-loglevel", "error", "-ss", seconds, "-i", path, "-frames:v", "1",
                                         "-f", "image2pipe", "-c:v", "png", "-"], capture_output=True, timeout=20,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if result.stdout:
                    return result.stdout
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            os.unlink(path)
        return None

    def ic7_media_load(names=None):
        """Runs in a worker thread."""
        for name in names or list(ic7_media_cards):
            status, data = vehicle_request(HOST, "GET", f"/media/{name}", timeout=20)
            still = None if status != 200 else ic7_video_still(data) if name.endswith(".mp4") else data
            ui(ic7_media_show, name, status, data, still)

    def ic7_send_media(name):
        _file, title, _hint, kind, limit = next(item for item in IC7_SETTINGS_MEDIA if item[0] == name)
        if ic7_busy():
            return
        kinds = [("Videos", "*.mp4 *.mov *.m4v *.avi *.mkv *.webm")] if kind == "mp4" else [("Pictures", "*.png *.jpg *.jpeg *.bmp *.webp")]
        path = filedialog.askopenfilename(parent=root, title=f"Choose a new file: {title}", filetypes=kinds + [("All files", "*")])
        if not path or not messagebox.askyesno(
                APP_NAME, f"Replace the {title[0].lower() + title[1:]} on the IC7 with {os.path.basename(path)}?\n\n"
                          "It is converted to the dash's size first if it needs it. The one on the IC7 now is not kept.", parent=root):
            return
        note = ic7_media_cards[name]["note"]

        def say(text, tone="muted"):
            note.configure(text=text, fg=WEB[tone])
        say("Checking the file…")

        def worker():
            try:
                good, message, ready = check_asset_file(path, kind, limit, name)
                if not good:
                    raise RuntimeError(message.lstrip("✗ "))
                log(message)
                ui(say, "Sending to the IC7…")
                with open(ready, "rb") as handle:
                    data = handle.read()
                reply = vehicle_json(HOST, "POST", f"/update?name={name}", data, timeout=90)
                if reply.get("state") != "done":
                    raise RuntimeError(reply.get("error") or reply.get("message") or "The IC7 did not take the file.")
            except Exception:
                ui(say, "Not replaced", "bad")
                raise
            log(f"Done — {title} replaced on the IC7.")
            ui(say, "Replaced on the IC7", "ok")
            ic7_media_load([name])
        ic7_run(worker)

    # ---------- reading and saving ----------
    def ic7_busy():
        if state["busy"] or ic7set["job"]:
            messagebox.showinfo(APP_NAME, "Genie is still busy with the last job. Try again in a moment.", parent=root)
            return True
        return False

    def ic7_run(worker):
        """A Genie job with Save off until it ends."""
        def ended():
            ic7set["job"] = False
            changes, tone, text = ic7_changes(), ic7set["tone"], ic7_status.cget("text")
            ic7_refresh()
            if not changes:
                ic7_say(text, tone)    # keep "Saved" in sight

        def job():
            try:
                worker()
            finally:
                ui(ended)
        ic7set["job"] = True
        ic7_save_btn.configure(state="disabled")
        start(job)

    def ic7_unsaved():
        """'You have 2 changes …' when something would be lost, else ''."""
        count = len(ic7_changes())
        return f"You have {count} change{'' if count == 1 else 's'} that {'is' if count == 1 else 'are'} not on the IC7." if count else ""

    def ic7_read(timeout=8):
        data = vehicle_json(HOST, "GET", "/settings", timeout=timeout)
        return data if isinstance(data.get("settings"), list) else None

    def ic7_load_quietly():
        """When the tab is opened or a unit connects: read again unless there are edits to lose."""
        if ic7set["loading"] or ic7set["job"] or ic7_changes():
            return
        ic7set["loading"] = True

        def worker():
            data = ic7_read()

            def show():
                ic7set["loading"] = False
                if data is None:
                    ic7_say("The IC7 is not answering", "bad")
                elif not ic7_changes() and not ic7set["job"]:   # nothing edited while it was read
                    ic7_fill(data)
            ui(show)
            if data is not None:
                ic7_media_load()
        threading.Thread(target=worker, daemon=True).start()

    def ic7_reload():
        unsaved = ic7_unsaved()
        if ic7_busy() or (unsaved and not messagebox.askyesno(
                APP_NAME, f"{unsaved}\n\nReading from the IC7 will replace them. Carry on?", default="no", icon="warning", parent=root)):
            return

        def worker():
            data = ic7_read()
            if data is None:
                raise RuntimeError(f"Could not read the settings from the IC7 at {HOST}.")
            ui(ic7_fill, data)
            ic7_media_load()
            log("Done — settings read from the IC7.")
        ic7_run(worker)

    def ic7_save():
        sent = ic7_changes()
        if not sent or ic7_busy():
            return
        names = {setting["id"]: setting["label"] for setting in ic7set["settings"]}
        ic7_say("Saving…")

        def worker():
            try:
                reply = vehicle_json(HOST, "POST", "/settings", json.dumps(sent).encode("utf-8"))
                if not reply.get("ok"):
                    problem = reply.get("error") or "refused"
                    for setting_id, label in names.items():   # "gear_1: 0 to 999 …" reads better with the name
                        problem = re.sub(rf"(^|; ){re.escape(setting_id)}:", lambda found: f"{found.group(1)}{label}:", problem)
                    raise RuntimeError(f"The IC7 did not save the settings:\n\n{problem}")
            except Exception:
                ui(ic7_say, "Not saved", "bad")
                raise
            log("Uploaded — IC7 settings saved: " + ", ".join(names[setting_id] for setting_id in sent))
            # some settings go through the dash's PIC, which reports them back a moment later
            deadline, data, waiting = time.time() + 8, None, list(sent)
            while waiting and time.time() < deadline:
                time.sleep(0.8)
                data = ic7_read(timeout=4) or data
                if data:
                    now = {setting["id"]: setting["value"] for setting in data["settings"]}
                    waiting = [setting_id for setting_id in sent if now.get(setting_id) != sent[setting_id]]

            def show():
                edits = {setting_id: value for setting_id, value in ic7_changes().items() if sent.get(setting_id) != value}
                if data:
                    ic7_fill(data, edits)
                if waiting:
                    ic7_say("Saved, but the IC7 doesn't show it yet: press Reload", "bad")
                    log("WARNING: the IC7 took the settings but doesn't show these yet: " + ", ".join(names[setting_id] for setting_id in waiting))
                else:
                    ic7_say(f"Saved: {len(sent)} setting{'' if len(sent) == 1 else 's'}", "ok")
                    log("Done — the IC7 shows the new settings.")
            ui(show)
        ic7_run(worker)

    ic7_reload_btn.configure(command=ic7_reload)
    ic7_save_btn.configure(command=ic7_save)
    settings_buttons = [ic7_reload_btn] + [card["choose"] for card in ic7_media_cards.values()]
    ic7_bind_wheel(ic7_media_frame)
    for ic7_event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        ic7_canvas.bind(ic7_event, ic7_wheel)
        ic7_body.bind(ic7_event, ic7_wheel)

    # The tab is only for firmware that has GET /settings (6.13+). Checked each time a unit connects,
    # so changing to an older unit hides it again.
    settings_support = {"ok": False}

    def settings_tab_state(enabled):
        if not settings_support["ok"]:
            if str(nb.select()) == str(page_set):
                nb.select(tab_repo)
            nb.hide(page_set)
        else:
            nb.tab(page_set, state="normal" if enabled else "disabled")

    def settings_tab_probe():
        def worker():
            data = ic7_read(timeout=4)

            def show():
                settings_support["ok"] = data is not None
                settings_tab_state(bool(mon.get("unit")) or debug["unlocked"])
                if data is not None:
                    ic7_load_quietly()
            ui(show)
        threading.Thread(target=worker, daemon=True).start()

    nb.bind("<<NotebookTabChanged>>",
            lambda _e: ic7_load_quietly() if str(nb.select()) == str(page_set) else None, add="+")

    # ---------- wiring ----------
    all_buttons = [add_btn, rm_btn, token_btn, join_btn, check_btn, install_sel_btn,
                   install_all_btn, refresh_btn, install_zip_btn, active_btn, dl_sel_btn, dl_all_btn, delete_btn, reboot_btn, restart_btn,
                   mac_read_btn, mac_save_btn, lapdata_btn, trk_download_btn, trk_upload_btn,
                   cfg_refresh_btn, cfg_dl_btn, cfg_dl_all_btn, cfg_backup_btn, cfg_restore_btn, cfg_up_btn, cfg_del_btn, sys_btn, fw_browse_btn]
    all_buttons += settings_buttons   # IC7 Settings tab
    all_buttons += vehicle_buttons   # Vehicle Setup tab

    def set_buttons():
        busy = state["busy"]
        for b in all_buttons:
            b.configure(state="disabled" if busy else "normal")
        if mon.get("unit"):
            join_btn.configure(state="disabled")   # greyed while the GARW device is connected
        fw_install_btn.configure(state="normal" if (state.get("fw") and not busy) else "disabled")
        for r in asset_rows.values():
            r["browse"].configure(state="disabled" if busy else "normal")
            r["upload"].configure(state="normal" if (r["ok"] and not busy and mon.get("unit")) else "disabled")
            r["show"].configure(state="normal" if (not busy and asset_state.get(r["fname"]) and r["kind"] == "png") else "disabled")
            r["save"].configure(state="normal" if (not busy and asset_state.get(r["fname"])) else "disabled")
        update_edit_buttons()

    after_box.bind("<<ComboboxSelected>>", lambda e: persist(), add="+")
    if paramiko is None:
        log(f"ERROR: the SSH library (paramiko) could not be loaded — {PARAMIKO_ERROR}. Every device tab stays locked.")
        if getattr(sys, "frozen", False):
            msg = ("This copy of GARW Genie couldn't load its SSH library (paramiko), so it can't talk to the GARW "
                   "device. The build is missing part of it — it is not something you can install yourself.\n\n"
                   f"Details: {PARAMIKO_ERROR}\n\n"
                   "Please download the latest release (or use 'Check for updates'), and report this message if it "
                   "keeps happening. Until then only the GitHub repos tab works.")
        else:
            msg = ("GARW Genie needs the Python package 'paramiko' to talk to the GARW device over SSH, and it "
                   f"couldn't be loaded:\n\n    {PARAMIKO_ERROR}\n\nOpen a terminal and run:\n\n"
                   f"    {os.path.basename(sys.executable)} -m pip install --upgrade paramiko\n\n"
                   "then start GARW Genie again. Until then only the GitHub repos tab works.")
        root.after(600, lambda: messagebox.showerror(APP_NAME, msg, parent=root))
    log(f"Settings: {CONFIG_PATH}")
    log(f"Log file: {log_path}  (every action and every SSH command; 30 days kept — 'Logs…' button opens the folder)"
        if log_path else "Log file could not be created.")
    if cfg.get("retro_font") and not fonts["retro"]:
        log("8-bit font requested but Press Start 2P could not be loaded — using the system font.")
    if added_defaults:
        log(f"Added {len(added_defaults)} default repo(s) from {DEFAULT_REPOS_FILE}: " + ", ".join(added_defaults))
    if repos:
        log(f"Tracking {len(repos)} GitHub repo(s): " + ", ".join(r.label for r in repos))
    dr = next((p for p in default_repos_paths() if p.is_file()), None)
    log(f"Default repo list: {dr}" if dr else
        f"No {DEFAULT_REPOS_FILE} found (put one next to the app to bundle default dashes).")
    for r in repos:                     # rules tighten over time; don't let an old cache hide a bad repo
        try:
            r.validate_cache()
        except ValidationError as e:
            r.error = "Not a v5 dash repo: " + str(e).splitlines()[0]
            log(f"{r.label}: {r.error}")
    fill_repo_tree()
    if initial_zip:
        root.after(1500, lambda: install_zip(initial_zip))
    pump()
    set_buttons()
    set_device_tabs(False)
    root.after(300, monitor_tick)
    try:
        root.mainloop()
    finally:
        ctl.close()


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def run_cli(args) -> int:
    def log(m):
        print(m, flush=True)
        FILE_LOG.info(m)

    def confirm(title, message):
        if args.yes:
            return True
        return input(f"{message}\n[y/N] ").strip().lower() in ("y", "yes")

    setup_file_log()
    cfg = load_config()
    if merge_default_repos(cfg):
        save_config(cfg)
    token = cfg.get("github_token", "")
    do_reboot = not args.no_reboot

    try:
        cfg_action = (args.list_configs or args.download_configs or args.upload_configs or args.sysinfo
                      or args.install_firmware or args.restart_app)
        if args.reboot and not (args.zip or args.install_repo or args.delete or args.list or cfg_action):
            if not preflight(log):
                return 3
            with IC7Device(log, confirm) as dev:
                dev.reboot()
            return 0

        if args.check_repos:
            repos = [e for e in (RepoEntry.from_dict(d) for d in cfg["repos"]) if e]
            if not repos:
                log("No repos tracked. Add one with --add-repo URL (or in the GUI).")
                return 0
            installed = {}
            if unit_reachable(timeout=1.5):
                with IC7Device(log, confirm) as dev:
                    dev.check_version()
                    installed = {r["name"]: r["source"] for r in dev.list_dashes()}
            for r in repos:
                try:
                    c = r.check(token)
                    if not r.is_downloaded():
                        r.download(token, log)
                    log(f"{r.label} [{r.branch}] {c['short']} {_fmt_date(c['date'])}  ->  {repo_status(r, installed)}")
                except (GitHubError, ValidationError) as e:
                    log(f"{r.label}: {e}")
            cfg["repos"] = [r.to_dict() for r in repos]
            save_config(cfg)
            return 0

        if args.add_repo:
            entry = RepoEntry.from_url(args.add_repo)
            if any(d.get("url") == entry.url for d in cfg["repos"]):
                log(f"{entry.label} already tracked.")
            else:
                entry.check(token)
                cfg["repos"].append(entry.to_dict())
                save_config(cfg)
                log(f"Added {entry.label} [{entry.branch}] @ {entry.latest_sha[:7]}")
            return 0

        pkgs: List[DashPackage] = []
        if args.zip:
            pkgs = validate_zip(args.zip)
        if args.install_repo:
            for url in args.install_repo:
                entry = RepoEntry.from_url(url)
                known = next((d for d in cfg["repos"] if d.get("url") == entry.url), None)
                if known:
                    entry = RepoEntry.from_dict(known)
                pkgs.extend(entry.fetch_packages(token, log, offline=not internet_reachable(2.0)))
                # remember it
                if not any(d.get("url") == entry.url for d in cfg["repos"]):
                    cfg["repos"].append(entry.to_dict())
                    save_config(cfg)
        if pkgs:
            log(f"Validated {len(pkgs)} dash(es): " + ", ".join(f"{p.name} ({len(p.files)} files)" for p in pkgs))
            for p in pkgs:
                for n in p.notes:
                    log(f"  note: {n}")
                for w in p.warnings:
                    log(f"  warning: {w}")

        if not (pkgs or args.delete or args.list or cfg_action):
            log("Nothing to do.")
            return 0
        if not preflight(log):
            return 3
        with IC7Device(log, confirm) as dev:
            if args.install_firmware:
                if not confirm("Install firmware?", f"Apply {args.install_firmware} to the unit at {HOST}? "
                               "Do not power off during the update."):
                    raise UploadAborted("Firmware update cancelled.")
                result = dev.install_firmware(args.install_firmware)
                if result["after"] == "both" and confirm(
                        "Remove legacy folder?", f"Remove the old {LEGACY_DIR} left behind by the installer?"):
                    dev.remove_legacy_dir()
                if do_reboot and not result.get("rebooted"):
                    dev.reboot()
                log("Done.")
                return 0
            if args.sysinfo:
                for k, v in dev.system_info():
                    log(f"  {k:<18} {v}")
                if not (pkgs or args.delete or args.list or args.list_configs
                        or args.download_configs or args.upload_configs):
                    return 0
            dev.check_version()
            if args.list:
                for r in dev.list_dashes():
                    s = r["source"] or {}
                    src = f"{s.get('owner')}/{s.get('repo')}@{(s.get('sha') or '')[:7]}" if s.get("repo") else "manual"
                    ok = "ok " if (r["has_qml"] and r["has_png"]) else "BAD"
                    log(f"  {ok} {r['name']:<20} {r['files']:>4} files   {src}")
            if args.list_configs:
                for r in dev.list_configs():
                    size = "missing" if r["size"] is None else f"{r['size']:,} B"
                    log(f"  {r['name']:<28} {size:>10}   used by: {', '.join(r['dashes']) or '-'}")
            if args.download_configs:
                names = [r["name"] for r in dev.list_configs() if r["size"] is not None]
                dev.download_configs(names, args.download_configs)
            sent = []
            if args.upload_configs:
                sent = dev.upload_configs(args.upload_configs)
                if sent:   # no reboot needed: the dash re-reads settings on a screen change
                    log("Reloading settings on the dash: Right, wait, Left …")
                    c = Controller()
                    c.tap("right"); time.sleep(SETTINGS_FLIP_S); c.tap("left"); c.close()
            if pkgs:
                dev.upload_all(pkgs)
            if args.delete:
                dev.delete_dashes(args.delete)
            if args.restart_app:
                dev.restart_dash_app()
            elif (pkgs or args.delete) and do_reboot:
                if args.reboot_after:
                    dev.reboot()
                else:
                    dev.restart_dash_app()
    except ValidationError as e:
        log(f"Validation failed: {e}")
        return 2
    except UploadAborted as e:
        log(str(e))
        return 4
    except (GitHubError, RuntimeError) as e:
        log(f"ERROR: {e}")
        return 1
    log("Done.")
    return 0


def load_course_tracks() -> list:
    """Every track GARW Genie knows with full gate data — the user's UserTracks.txt and, for admin track
    editors, the Tracks.txt beside the app — for matching logs to point-to-point courses."""
    if _lt is None:
        return []
    out = []
    p = CONFIG_DIR / "UserTracks.txt"
    if p.is_file():
        try:
            out += _lt.UserTrackDB.parse(p.read_bytes()).tracks
        except Exception:
            pass
    here = Path(__file__).resolve().parent
    for d in dict.fromkeys((app_dir(), here, CONFIG_DIR)):
        for nm in ("Tracks.txt", "tracks.txt"):
            c = Path(d) / nm
            if c.is_file():
                try:
                    out += _lt.parse_admin_tracks(c.read_bytes()).tracks
                except Exception:
                    pass
                return out
    return out


def run_lap_analysis(path: Optional[str]) -> int:
    """The full analysis window (Qt), in its own process. A windowed build has no console, so everything —
    Python tracebacks and native crashes — goes to the parent's lap_analysis.log, and an error is also shown."""
    import faulthandler
    import traceback
    log_path = LOG_DIR / "lap_analysis.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None or getattr(sys, "frozen", False):
            sys.stdout = fh
        if sys.stderr is None or getattr(sys, "frozen", False):
            sys.stderr = fh
        faulthandler.enable(fh)                      # segfaults in Qt/OpenGL leave a trace too
    except OSError:
        fh = None
    try:
        from PySide6 import QtCore, QtWidgets
        if os.environ.get("LAPANALYSIS_SAFE_GL"):     # must be set before the QApplication exists
            QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_UseSoftwareOpenGL)
        # Qt's own warnings and fatal errors: on Windows a GUI program sends them to the debugger, so without
        # this a Qt or driver failure leaves nothing in the log
        _qt_kinds = {QtCore.QtMsgType.QtDebugMsg: "debug", QtCore.QtMsgType.QtInfoMsg: "info",
                     QtCore.QtMsgType.QtWarningMsg: "warning", QtCore.QtMsgType.QtCriticalMsg: "critical",
                     QtCore.QtMsgType.QtFatalMsg: "FATAL"}

        def _qt_message(kind, ctx, msg):
            if kind == QtCore.QtMsgType.QtDebugMsg:
                return
            try:
                where = f" ({ctx.category})" if getattr(ctx, "category", None) not in (None, "", "default") else ""
                print(f"[qt {_qt_kinds.get(kind, kind)}{where}] {msg}", flush=True)
            except Exception:                        # noqa: BLE001
                pass
        QtCore.qInstallMessageHandler(_qt_message)
        qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
        try:                                         # what a crash report needs to be useful
            import PySide6
            import pyqtgraph
            print(f"environment: {platform.system()} {platform.release()}, Python {platform.python_version()}, "
                  f"PySide6 {PySide6.__version__} (Qt {QtCore.qVersion()}), pyqtgraph {pyqtgraph.__version__}, "
                  f"Qt platform {qapp.platformName()}, session {os.environ.get('XDG_SESSION_TYPE', '-')}"
                  f"{', software GL' if os.environ.get('LAPANALYSIS_SAFE_GL') else ''}", flush=True)
        except Exception:                            # noqa: BLE001
            pass
        from lapanalysis.ui import app as la_app
        from lapanalysis.ui import qtfixes as _qtfixes
        if _qtfixes.applied:
            print("PySide6 leaks a reference to None on every void call with this Python; applied the work-around "
                  "(Python 3.12+ or a fixed PySide6 doesn't need it)", flush=True)
        from lapanalysis import trackmatch
        trackmatch.register_tracks(load_course_tracks())
        # Fires once the event loop runs, i.e. after the window has been built and shown — the tab then
        # leaves its "Opening…" state.
        def report():
            shown = [w for w in QtWidgets.QApplication.topLevelWidgets() if w.isVisible() and w.windowTitle()]
            if shown and platform.system() == "Windows":
                # Qt can think a window is shown while Windows keeps it hidden (an inherited SW_HIDE start-up
                # flag). Ask the OS, and force it on screen if needed.
                import ctypes
                hwnd = int(shown[0].winId())
                if not ctypes.windll.user32.IsWindowVisible(hwnd):
                    print("window hidden by Windows — forcing it visible", flush=True)
                    ctypes.windll.user32.ShowWindow(hwnd, 1)          # SW_SHOWNORMAL
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
                    QtCore.QTimer.singleShot(300, report)
                    return
            if shown:
                g = shown[0].frameGeometry()
                print(f"LAPANALYSIS_READY  window {g.width()}x{g.height()} at {g.x()},{g.y()}", flush=True)
            else:
                print("no visible window yet — retrying", flush=True)
                QtCore.QTimer.singleShot(500, report)
        QtCore.QTimer.singleShot(0, report)
        # Hang watchdog: if the window stops responding for 20 s (a graphics driver stuck inside a draw call
        # looks like that — Windows then offers to close it), every thread's Python stack goes to the log,
        # showing exactly where it got stuck. Re-armed every 2 s while the window is responsive.
        if fh is not None:
            def _rearm():
                try:
                    faulthandler.dump_traceback_later(20, repeat=False, file=fh)
                except Exception:                    # noqa: BLE001
                    pass
            _rearm()
            _wd = QtCore.QTimer()
            _wd.timeout.connect(_rearm)
            _wd.start(2000)
            qapp._garw_watchdog = _wd                # keep it alive
        try:
            return la_app.launch(path)
        finally:
            try:
                faulthandler.cancel_dump_traceback_later()
            except Exception:                        # noqa: BLE001
                pass
    except BaseException as e:
        if isinstance(e, SystemExit):
            raise
        tb = traceback.format_exc()
        print(tb, flush=True)
        try:
            import tkinter as _tk
            from tkinter import messagebox as _mb
            r = _tk.Tk()
            r.withdraw()
            _mb.showerror("Lap Analysis", f"The full analysis window couldn't start:\n\n{type(e).__name__}: {e}\n\n"
                                         f"Full details: {log_path}", parent=r)
            r.destroy()
        except Exception:
            pass
        return 1


def _quiet_gtk_modules() -> None:
    """Linux: desktops often put 'atk-bridge' (and 'gail') in GTK_MODULES. Current GTK has that built in and
    prints 'Not loading module "atk-bridge": The functionality is provided by GTK natively. Please try to not
    load it.' whenever something loads GTK (the Qt analysis window's GTK theme, file pickers, the browser
    hand-off). Harmless, but it alarms people — drop those two from this process and its children.
    Accessibility is unaffected: GTK provides it itself."""
    if not sys.platform.startswith("linux"):
        return
    mods = os.environ.get("GTK_MODULES")
    if not mods:
        return
    keep = [m for m in mods.split(":") if m and m not in ("atk-bridge", "gail")]
    if keep:
        os.environ["GTK_MODULES"] = ":".join(keep)
    else:
        os.environ.pop("GTK_MODULES", None)


def self_check(report: Optional[str] = None) -> int:
    """`--self-check [report.txt]`: print whether every library the app needs loads in THIS build/interpreter
    (and write it to report.txt — a windowed Windows build has no console to print to). The build scripts
    run it on the finished app, so a build that can't load paramiko never ships."""
    import importlib
    lines: List[str] = []

    def print(*a):                                  # noqa: A001 — console when there is one, and the report
        lines.append(" ".join(str(x) for x in a))
        if sys.stdout is not None:
            try:
                sys.stdout.write(lines[-1] + "\n")
            except Exception:                       # noqa: BLE001
                pass
    ok = True
    for mod, required in (("paramiko", True), ("cryptography", True), ("bcrypt", True), ("nacl", True),
                          ("certifi", True), ("PIL", True), ("numpy", False), ("PySide6", False),
                          ("pyqtgraph", False), ("bleak", False), ("laptimer", False), ("lapanalysis", False)):
        try:
            m = importlib.import_module(mod)
            print(f"ok      {mod} {getattr(m, '__version__', '')}")
        except Exception as e:                      # noqa: BLE001
            print(f"{'MISSING' if required else 'missing'} {mod}: {type(e).__name__}: {e}")
            ok = ok and not required
    if paramiko is None:
        ok = False
        print(f"MISSING paramiko at startup: {PARAMIKO_ERROR}")
    sd = bundled_dash_dir("ServiceDash")                # shipped inside the app (--add-data dashes)
    if sd is None:
        ok = False
        print("MISSING bundled dash ServiceDash (dashes/ServiceDash) — add --add-data for 'dashes' to the build")
    else:
        print(f"ok      bundled dash ServiceDash ({sd})")
    if _LA_ERROR:
        print(f"note    Lap Analysis tab: {_LA_ERROR}")
    try:
        import tkinter as _tk
        print(f"note    {platform.system()} {platform.release()}, Python {platform.python_version()}, "
              f"Tk {_tk.Tcl().eval('info patchlevel')}")
    except Exception as e:                          # noqa: BLE001
        print(f"note    Tk not available: {e}")
    print("SELF-CHECK", "OK" if ok else "FAILED")
    if report:
        with open(report, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0 if ok else 1


def main(argv=None):
    _quiet_gtk_modules()
    a = list(sys.argv[1:] if argv is None else argv)
    if "--self-check" in a:
        rest = a[a.index("--self-check") + 1:]
        return self_check(rest[0] if rest and not rest[0].startswith("-") else None)
    if "--web-controller" in a:                     # second process started by the Controller tab
        rest = a[a.index("--web-controller") + 1:]
        url = rest[0] if rest and not rest[0].startswith("-") else web_controller_url(HOST)
        title = rest[1] if len(rest) > 1 and not rest[1].startswith("-") else None
        return run_web_controller(url, title)
    if "--lap-analysis" in a:                       # second process started by the Lap Analysis tab
        rest = a[a.index("--lap-analysis") + 1:]
        return run_lap_analysis(rest[0] if rest and not rest[0].startswith("-") else None)
    import argparse
    ap = argparse.ArgumentParser(prog="garw_genie", description=f"{APP_NAME} v{APP_VERSION}")
    ap.add_argument("zip", nargs="?", help="dash .zip to upload (optional; pre-fills the GUI)")
    ap.add_argument("--cli", action="store_true", help="run without a window")
    ap.add_argument("--no-reboot", action="store_true", help="do nothing after dash changes (default: restart the dash app)")
    ap.add_argument("-y", "--yes", action="store_true", help="CLI: answer yes to confirmations")
    g = ap.add_argument_group("CLI actions")
    g.add_argument("--list", action="store_true", help="list dashes installed on the device")
    g.add_argument("--delete", metavar="NAME", nargs="+", help="delete dash(es) from the device")
    g.add_argument("--reboot", action="store_true", help="reboot the device")
    g.add_argument("--add-repo", metavar="URL", help="track a GitHub dash repo")
    g.add_argument("--check-repos", action="store_true", help="check tracked repos for updates and cache the downloads")
    g.add_argument("--install-repo", metavar="URL", nargs="+", help="download dash repo(s) and install")
    g.add_argument("--list-configs", action="store_true", help=f"list settings files in {SCREEN_CONFIGS_DIR}")
    g.add_argument("--download-configs", metavar="DIR", help="save all settings files into DIR")
    g.add_argument("--upload-configs", metavar="FILE", nargs="+", help=f"copy local file(s) into {SCREEN_CONFIGS_DIR}")
    g.add_argument("--sysinfo", action="store_true", help="print OS / CPU / RAM / storage info from the unit")
    g.add_argument("--install-firmware", metavar="FILE", help="apply a firmware package (.zip with .tar.cpt, or .tar.cpt)")
    g.add_argument("--restart-app", action="store_true", help="restart the GARW binary (no OS reboot)")
    g.add_argument("--reboot-after", action="store_true", help="after dash changes reboot the unit instead of restarting the app")
    args = ap.parse_args(argv)

    cli_action = any([args.list, args.delete, args.reboot, args.add_repo, args.check_repos, args.install_repo,
                      args.list_configs, args.download_configs, args.upload_configs, args.sysinfo,
                      args.install_firmware, args.restart_app])
    if args.cli or cli_action:
        if args.cli and not (args.zip or cli_action):
            ap.error("--cli needs a zip path or an action (--list, --reboot, --install-repo …)")
        return run_cli(args)
    run_gui(args.zip)
    return 0


if __name__ == "__main__":
    sys.exit(main())
