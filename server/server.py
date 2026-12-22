#!/usr/bin/env python3
"""
YouTube Quality Downloader - local companion server (Task 2-c).

A small Flask app bound to http://127.0.0.1:8765 that exposes the REST API
described in CONTRACT.md ("Server REST API" section) for the Chrome MV3
extension:

    GET  /health            -> liveness probe + versions / ffmpeg / downloads dir
    POST /formats           -> video metadata + quality list + subtitles, or
                               a playlist entry list ("playlist": true)
    POST /download          -> queue one job (url) or a batch (urls[])
    GET  /status/<job_id>   -> poll progress of a download job
    GET  /jobs              -> active + recent jobs (queue view)
    POST /jobs/clear        -> drop finished/errored/cancelled jobs from the queue view
    POST /cancel            -> cancel a queued or running job
    GET  /history           -> recent finished/errored downloads (persisted)
    POST /open-folder       -> open the downloads folder in the OS file manager

Integration rules implemented EXACTLY per CONTRACT.md:
  * Every application error is HTTP 200 with {"ok": false, "error": "..."}.
    The single exception is an unknown job id, which is HTTP 404 with the
    same JSON shape ({"ok": false, "error": "Unknown job"}).
  * CORS headers are attached to EVERY response (the extension runs on a
    chrome-extension:// origin and talks to this local server from JS).
  * OPTIONS preflight requests return HTTP 204 with the CORS headers.

Design notes:
  * Jobs live in an in-memory dict guarded by a threading.Lock. A pool of
    MAX_CONCURRENT_DOWNLOADS daemon worker threads pulls job ids off a
    queue.Queue, so several downloads run in parallel (v2: three slots,
    v2.5: six).
  * Cancellation is cooperative: /cancel flags the job, the progress hook
    raises a local sentinel exception and the job is marked 'cancelled'.
  * Since v2.3, auto-generated captions are downloaded too
    (writeautomaticsub): when a subtitle language was requested, the track
    is embedded into the video (with ffmpeg) and a subtitle sidecar file
    is ALSO fetched next to the download (v2.5: in a background daemon
    thread, with the same cookies/JS-runtime/FFmpeg/player-client plumbing
    as the main pass and fallback language variants, so YouTube's
    auto-caption tracks actually download). A video downloaded WITHOUT a
    requested subtitle gets no sidecar. Cancelled/failed jobs clean up
    their own partial, fragment and corrupt leftover files.
  * A capped history (newest first, max 100 items) is persisted to
    server/history.json; persistence problems are logged but never break a
    download.
  * yt-dlp errors (network failures, unavailable videos, ...) are converted
    to short human-readable messages instead of Python tracebacks.

Only stdlib + flask + yt-dlp are required (see requirements.txt).
ffmpeg is optional: when present, MP3 extraction and merged MP4 downloads
are enabled (the server tells the extension via the "ffmpeg" flag).
Since v2.2 the server also auto-installs a static FFmpeg build into
server/bin when no system FFmpeg is found (opt-out: YQD_AUTO_FFMPEG=0).

v2.4: single-instance guard + watchdog-friendly. main() exits politely
when another instance already answers /health (so double-starting can
never fight over port 8765), and server/companion_watchdog.py - which
install.py registers with the OS autostart - keeps the server alive so
users no longer have to open start_server.bat themselves.

v2.5: download-queue speed + subtitle fixes. MAX_CONCURRENT_DOWNLOADS
3 -> 6; the subtitle sidecar pass runs in a short-lived background daemon
thread (the download worker immediately takes the next queued job instead
of waiting for a second full yt-dlp extraction); the sidecar pass now
reuses cookies / JS runtime / FFmpeg location / the remembered player
client for the video and requests fallback language variants ('pt-BR'
also tries 'pt', 'ar-orig' also tries 'ar' - YouTube auto-caption keys
are often only available under the base code); with FFmpeg it converts
auto-caption VTT tracks into proper .srt sidecars; and the /formats
subtitle entries carry full language names ('name' taken from the yt-dlp
track entry or a built-in ISO-639 table; None -> the UI shows the raw
code, exactly like before).
"""

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path

import yt_dlp
from flask import Flask, jsonify, request

# =============================================================================
# SECTION 1 - Constants and logging configuration
# =============================================================================
# The extension hard-codes this base URL (see CONTRACT.md): http://127.0.0.1:8765
HOST = '127.0.0.1'
PORT = 8765
SERVER_VERSION = '2.5.1'

# v2: how many downloads run at the same time (worker pool size).
# v2.5: raised 3 -> 6 so long batch/playlist queues drain twice as fast -
# each worker only runs one yt-dlp pass (the subtitle sidecar moved off the
# worker onto a background thread), and six light yt-dlp processes stay
# comfortable on normal desktop machines.
MAX_CONCURRENT_DOWNLOADS = 6
# v2: hard cap for one batch request (/download with "urls": [...]).
MAX_BATCH_URLS = 50
# v2: hard cap for playlist entries returned by /formats.
MAX_PLAYLIST_ENTRIES = 200

# In-memory job table caps: once more than JOBS_MAX_HISTORY jobs exist, the
# oldest FINISHED/ERROR jobs are dropped (running jobs are never dropped).
JOBS_MAX_HISTORY = 200

# Persisted history caps: at most 100 items, newest first, server/history.json.
HISTORY_MAX = 100

# One log format for the whole app: plain English, timestamped.
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('yqd')

# Directory of this file (server/). Used for history.json and as the fallback
# downloads location if ~/Downloads cannot be used.
BASE_DIR = Path(__file__).resolve().parent
HISTORY_PATH = BASE_DIR / 'history.json'
# Optional user-supplied cookies (Netscape format). When present, they are
# handed to yt-dlp for every request - the documented fix for YouTube's
# 'Sign in to confirm you're not a bot' verification.
COOKIES_FILE = BASE_DIR / 'cookies.txt'


# =============================================================================
# SECTION 2 - yt-dlp exception classes (import-safe across versions)
# =============================================================================
def _collect_ytdlp_errors():
    """Collect yt-dlp exception classes defensively.

    DownloadError is what YoutubeDL.download()/extract_info() raise for almost
    every failure (network problems, unavailable videos, bot checks, ...).
    ExtractorError can also escape in some code paths. YoutubeDLError is their
    common base class on modern versions. We collect whatever exists so the
    except-clauses below never crash with an AttributeError on odd versions.
    """
    classes = []
    for name in ('DownloadError', 'ExtractorError', 'YoutubeDLError'):
        cls = getattr(yt_dlp.utils, name, None)
        if isinstance(cls, type) and cls not in classes:
            classes.append(cls)
    return tuple(classes)


# Any of these means the failure came from yt-dlp and deserves a friendly
# human-readable message instead of a raw traceback string.
YTDLP_ERRORS = _collect_ytdlp_errors()


# =============================================================================
# SECTION 3 - Downloads directory resolution
# =============================================================================
def _resolve_downloads_dir():
    """Pick the directory where videos are saved.

    Preference order:
      1. ~/Downloads - created if missing; used when it exists or can be
         created (this is what desktop users expect).
      2. Fallback: <server dir>/downloads (created on demand) for sandboxed
         or unusual environments where ~/Downloads is not writable.
    The chosen directory is logged at startup.
    """
    home_downloads = Path.home() / 'Downloads'
    try:
        # mkdir(..., exist_ok=True) succeeds when it already exists and
        # creates it otherwise; raises on permission problems etc.
        home_downloads.mkdir(parents=True, exist_ok=True)
        return home_downloads
    except Exception as exc:  # noqa: BLE001 - any failure -> use fallback
        log.warning('Could not use ~/Downloads (%s); falling back to a '
                    'server-local "downloads" folder.', exc)

    fallback = BASE_DIR / 'downloads'
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001 - keep going even if this fails
        log.error('Could not create fallback downloads dir %s: %s', fallback, exc)
    return fallback


DOWNLOADS_DIR = _resolve_downloads_dir()


# -----------------------------------------------------------------------------
# v2.1: user-configurable download folder, persisted to server/settings.json.
# The options page edits it through GET/POST /settings; empty value resets to
# the automatic default resolved above.
# -----------------------------------------------------------------------------
SETTINGS_PATH = BASE_DIR / 'settings.json'
_SETTINGS_LOCK = threading.Lock()
_SETTINGS = {'download_dir': None}  # in-memory copy of settings.json


def _load_settings_disk():
    """Read settings.json once at import time (best effort, never fatal)."""
    try:
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                _SETTINGS['download_dir'] = data.get('download_dir') or None
    except Exception as exc:  # noqa: BLE001 - settings are optional
        log.warning('Could not read %s: %s (using defaults)', SETTINGS_PATH, exc)


_load_settings_disk()

# A folder set through /settings overrides the auto-resolved default.
if _SETTINGS['download_dir']:
    try:
        _configured = Path(_SETTINGS['download_dir']).expanduser()
        _configured.mkdir(parents=True, exist_ok=True)
        DOWNLOADS_DIR = _configured
        log.info('Using configured download folder: %s', DOWNLOADS_DIR)
    except Exception as exc:  # noqa: BLE001 - fall back to the default
        log.warning('Configured download folder %r is not usable (%s); '
                    'using %s instead.', _SETTINGS['download_dir'], exc,
                    DOWNLOADS_DIR)


def set_download_dir(raw):
    """Validate, apply and persist a new download folder.

    Accepts an absolute path (recommended, e.g. 'D:\\YouTube Downloads') or a
    relative path (resolved against the server folder). An empty string resets
    to the automatic default. Raises ValueError with a friendly message when
    the folder cannot be created; returns the resolved Path on success.
    """
    global DOWNLOADS_DIR
    text = (raw or '').strip()
    with _SETTINGS_LOCK:
        if not text:
            # Reset to the automatic default.
            default_dir = _resolve_downloads_dir()
            _SETTINGS['download_dir'] = None
            try:
                SETTINGS_PATH.write_text(
                    json.dumps(_SETTINGS, ensure_ascii=False, indent=2),
                    encoding='utf-8')
            except Exception as exc:  # noqa: BLE001 - persistence is best-effort
                log.warning('Could not persist %s: %s', SETTINGS_PATH, exc)
            DOWNLOADS_DIR = default_dir
            log.info('Download folder reset to the default: %s', DOWNLOADS_DIR)
            return default_dir
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = BASE_DIR / path
        try:
            path.mkdir(parents=True, exist_ok=True)
            if not path.is_dir():
                raise ValueError('not a directory')
        except Exception as exc:  # noqa: BLE001 - report a friendly error
            raise ValueError(
                f'Could not use "{text}" as the download folder: {exc}') from exc
        _SETTINGS['download_dir'] = str(path)
        try:
            SETTINGS_PATH.write_text(
                json.dumps(_SETTINGS, ensure_ascii=False, indent=2),
                encoding='utf-8')
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            log.warning('Could not persist %s: %s', SETTINGS_PATH, exc)
        DOWNLOADS_DIR = path
        log.info('Download folder changed to: %s', DOWNLOADS_DIR)
        return path


# =============================================================================
# SECTION 3c - Automatic FFmpeg provisioning (v2.2)
# =============================================================================
# Machines without FFmpeg cannot merge separate video+audio streams, so
# clicking 2160p/1080p silently degrades to 720p progressive. To fix that the
# server downloads a static FFmpeg build (per platform) into server/bin the
# first time it starts without a system FFmpeg. The whole flow is best
# effort: it never raises, never blocks import, and can be switched off with
# YQD_AUTO_FFMPEG=0 (this is also how the offline test suite opts out).
FFMPEG_BIN_DIR = BASE_DIR / 'bin'
if sys.platform == 'win32':
    _BUNDLED_FFMPEG = FFMPEG_BIN_DIR / 'ffmpeg.exe'
    _BUNDLED_FFPROBE = FFMPEG_BIN_DIR / 'ffprobe.exe'
else:
    _BUNDLED_FFMPEG = FFMPEG_BIN_DIR / 'ffmpeg'
    _BUNDLED_FFPROBE = FFMPEG_BIN_DIR / 'ffprobe'

# Statuses: 'unknown' -> import just happened; 'disabled' -> YQD_AUTO_FFMPEG=0;
# 'ready' -> system or bundled ffmpeg found; 'fetching' -> downloading now;
# 'failed' -> download/extract problem (the error field says what happened);
# 'missing' -> no ffmpeg anywhere (kept for completeness/reporting).
FFMPEG_STATE = {'status': 'unknown', 'progress': None, 'error': None}
_FFMPEG_LOCK = threading.Lock()

# Download bookkeeping: temporary archive file inside BASE_DIR (always
# deleted afterwards) and a sanity cap so a broken mirror can never fill
# the user's disk.
_FFMPEG_PART_FILE = BASE_DIR / 'ffmpeg-download.part'
_FFMPEG_MAX_BYTES = 500 * 1024 * 1024  # no official static build is this big

_FFMPEG_FETCH_STARTED = False   # guards the one-shot daemon thread
_FFMPEG_FETCH_LOCK = threading.Lock()


def ffmpeg_available():
    """True when FFmpeg can be used: on PATH or bundled in server/bin."""
    try:
        if shutil.which('ffmpeg'):
            return True
        return _BUNDLED_FFMPEG.is_file()
    except Exception:  # noqa: BLE001 - a broken PATH must not crash callers
        return False


def _ffmpeg_location_opt():
    """yt-dlp opts fragment pointing at the bundled FFmpeg, when needed.

    {} when a system FFmpeg is on PATH (yt-dlp finds it itself) or when
    nothing is available; {'ffmpeg_location': server/bin} when only the
    bundled build exists - that is what makes 2160p/1080p merging work on
    machines without a system-wide FFmpeg.
    """
    try:
        if shutil.which('ffmpeg'):
            return {}
    except Exception:  # noqa: BLE001 - treat as "not on PATH"
        pass
    try:
        if _BUNDLED_FFMPEG.is_file():
            return {'ffmpeg_location': str(FFMPEG_BIN_DIR)}
    except Exception:  # noqa: BLE001 - treat as "not bundled either"
        pass
    return {}


def _cleanup_ffmpeg_part_file():
    """Delete the temporary .part download file (best effort, never raises)."""
    try:
        if _FFMPEG_PART_FILE.exists():
            _FFMPEG_PART_FILE.unlink()
    except Exception as exc:  # noqa: BLE001 - cleanup is best effort
        log.warning('Could not remove %s: %s', _FFMPEG_PART_FILE, exc)


def _set_ffmpeg_failed(message):
    """Record a failed FFmpeg auto-install (friendly message, never raises)."""
    log.warning('%s', message)
    _cleanup_ffmpeg_part_file()
    with _FFMPEG_LOCK:
        FFMPEG_STATE.update(status='failed', progress=None, error=message)


def _download_ffmpeg_archive(url):
    """Stream `url` into the .part file, updating FFMPEG_STATE['progress'].

    Reads in 256 KB chunks; when the server sends a Content-Length header
    the state carries an int percent (0-100). Raises on network errors or
    when the 500 MB sanity cap is exceeded - the caller turns any failure
    into FFMPEG_STATE['status'] = 'failed' and cleans the file up.
    """
    request = urllib.request.Request(
        url, headers={'User-Agent': 'youtube-quality-downloader-companion'})
    with urllib.request.urlopen(request, timeout=30) as resp:  # noqa: S310
        try:
            total = int(resp.headers.get('Content-Length') or 0) or None
        except (TypeError, ValueError):
            total = None
        done = 0
        with open(_FFMPEG_PART_FILE, 'wb') as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > _FFMPEG_MAX_BYTES:
                    raise RuntimeError(
                        'the static FFmpeg download exceeded the 500 MB '
                        'sanity cap and was aborted')
                if total:
                    with _FFMPEG_LOCK:
                        FFMPEG_STATE['progress'] = max(
                            0, min(100, int(done * 100 / total)))
                out.write(chunk)
    return _FFMPEG_PART_FILE


def _fetch_ffmpeg_windows():
    """Download a static FFmpeg build for Windows into server/bin.

    Source: gyan.dev 'release-essentials' ZIP. The binaries live under a top
    folder like 'ffmpeg-9.1-essentials_build/bin/ffmpeg.exe', so archive
    members are matched by basename and only the two executables are
    extracted into FFMPEG_BIN_DIR.
    """
    part = _download_ffmpeg_archive(
        'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip')
    wanted = {'ffmpeg.exe', 'ffprobe.exe'}
    extracted = set()
    with zipfile.ZipFile(part) as archive:
        for member in archive.namelist():
            name = os.path.basename(member).lower()
            if name in wanted and name not in extracted:
                extracted.add(name)
                with archive.open(member) as src, \
                        open(FFMPEG_BIN_DIR / name, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
    if 'ffmpeg.exe' not in extracted:
        raise RuntimeError('ffmpeg.exe was not found in the downloaded archive')


def _fetch_ffmpeg_linux():
    """Download a static FFmpeg build for Linux into server/bin.

    Source: BtbN 'linux64-gpl' tar.xz. The archive members '.../bin/ffmpeg'
    and '.../bin/ffprobe' are stream-extracted (no full unpack) and made
    executable.
    """
    part = _download_ffmpeg_archive(
        'https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/'
        'ffmpeg-master-latest-linux64-gpl.tar.xz')
    extracted = set()
    with tarfile.open(part, 'r:xz') as archive:
        for member in archive:
            name = os.path.basename(member.name)
            if name in ('ffmpeg', 'ffprobe') and member.isfile():
                src = archive.extractfile(member)
                if src is None:
                    continue
                extracted.add(name)
                with src, open(FFMPEG_BIN_DIR / name, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
                os.chmod(FFMPEG_BIN_DIR / name, 0o755)
    if 'ffmpeg' not in extracted:
        raise RuntimeError('the ffmpeg binary was not found in the archive')


def _fetch_ffmpeg_darwin():
    """Download the two evermeet.cx one-binary ZIPs into server/bin.

    macOS has no single official static bundle, so ffmpeg.zip and
    ffprobe.zip are fetched separately; each contains exactly one binary,
    which is unzipped into FFMPEG_BIN_DIR and made executable.
    """
    for name, url in (
            ('ffmpeg', 'https://evermeet.cx/ffmpeg/get/zip'),
            ('ffprobe', 'https://evermeet.cx/ffmpeg/get/ffprobe/zip')):
        part = _download_ffmpeg_archive(url)
        found = False
        with zipfile.ZipFile(part) as archive:
            for member in archive.namelist():
                if os.path.basename(member) == name:
                    with archive.open(member) as src, \
                            open(FFMPEG_BIN_DIR / name, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
                    os.chmod(FFMPEG_BIN_DIR / name, 0o755)
                    found = True
                    break
        if not found:
            raise RuntimeError(
                f'{name} was not found in the downloaded archive')


def _auto_fetch_ffmpeg():
    """One-shot background FFmpeg auto-install (runs in a daemon thread).

    Flow:
      * YQD_AUTO_FFMPEG=0 (tests / opt-out) -> status 'disabled', no network.
      * ffmpeg already available            -> status 'ready', nothing to do.
      * otherwise                           -> status 'fetching' and a static
        build is downloaded into server/bin:
            win32  -> gyan.dev release-essentials ZIP (ffmpeg.exe/ffprobe.exe)
            linux  -> BtbN linux64-gpl tar.xz (bin/ffmpeg, bin/ffprobe)
            darwin -> two evermeet.cx one-binary ZIPs
        The extracted binaries make ffmpeg_available() True from then on and
        are handed to yt-dlp via _ffmpeg_location_opt() on every download.

    Never raises: any problem is recorded in FFMPEG_STATE as status 'failed'
    with a short, user-presentable error, and the .part download file is
    removed so no half-downloaded archive is left behind.
    """
    try:
        if os.environ.get('YQD_AUTO_FFMPEG') == '0':
            with _FFMPEG_LOCK:
                FFMPEG_STATE.update(status='disabled', progress=None,
                                    error=None)
            return
        if ffmpeg_available():
            with _FFMPEG_LOCK:
                FFMPEG_STATE.update(status='ready', progress=None, error=None)
            return
        with _FFMPEG_LOCK:
            FFMPEG_STATE.update(status='fetching', progress=None, error=None)
        log.info('FFmpeg not found - downloading a static build into %s '
                 '(this happens once; MP3 extraction and 2160p/1080p '
                 'merging will work once it finishes)', FFMPEG_BIN_DIR)
        FFMPEG_BIN_DIR.mkdir(parents=True, exist_ok=True)
        if sys.platform == 'win32':
            _fetch_ffmpeg_windows()
        elif sys.platform == 'linux':
            _fetch_ffmpeg_linux()
        elif sys.platform == 'darwin':
            _fetch_ffmpeg_darwin()
        else:
            _set_ffmpeg_failed('Please install FFmpeg manually '
                               '(https://ffmpeg.org).')
            return
        _cleanup_ffmpeg_part_file()
        if _BUNDLED_FFMPEG.is_file():
            with _FFMPEG_LOCK:
                FFMPEG_STATE.update(status='ready', progress=100, error=None)
            log.info('FFmpeg auto-install complete: %s', _BUNDLED_FFMPEG)
        else:
            _set_ffmpeg_failed('The FFmpeg download finished but the binary '
                               'was not found in the archive.')
    except Exception as exc:  # noqa: BLE001 - never raise out of the thread
        _set_ffmpeg_failed(f'FFmpeg auto-install failed: {exc}')


def _kick_ffmpeg_fetch():
    """Start the one-shot FFmpeg auto-install thread (at most once).

    Called once at import time. The module-level flag + lock guarantee the
    fetch thread can never be started twice. Fully exception-proof so that
    importing server.py (e.g. in the offline test suite with
    YQD_AUTO_FFMPEG=0) can never fail or touch the network because of it.
    """
    global _FFMPEG_FETCH_STARTED
    try:
        with _FFMPEG_FETCH_LOCK:
            if _FFMPEG_FETCH_STARTED:
                return
            _FFMPEG_FETCH_STARTED = True
        threading.Thread(target=_auto_fetch_ffmpeg, daemon=True,
                         name='yqd-ffmpeg-fetch').start()
    except Exception as exc:  # noqa: BLE001 - import must never break
        log.warning('Could not start the FFmpeg auto-install thread: %s', exc)


# Kick the one-shot auto-install right away (after the download-dir/settings
# setup above): by the time the user clicks a 2160p/1080p quality the
# bundled binary is usually already in place.
_kick_ffmpeg_fetch()


def _apply_cookies(opts):
    """Add cookie support to a yt-dlp opts dict when server/cookies.txt exists.

    YouTube bot-checks some IPs ('Sign in to confirm you're not a bot');
    supplying cookies exported from a logged-in browser (Netscape format)
    is the documented fix. The file is optional - when absent, yt-dlp runs
    anonymously as before.
    """
    if COOKIES_FILE.is_file():
        opts['cookiefile'] = str(COOKIES_FILE)
        log.info('Using cookies file: %s', COOKIES_FILE)


def _detect_js_runtime():
    """Best-effort detection of a JavaScript runtime yt-dlp can use.

    Recent yt-dlp versions need a JS runtime (Deno by default) to solve
    YouTube's player challenges; without one extraction is slower and some
    qualities may be missing ('No supported JavaScript runtime could be
    found' warning). Any of the names below satisfies it.
    """
    for name in ('deno', 'node', 'bun', 'qjs', 'quickjs'):
        try:
            if shutil.which(name):
                return name
        except Exception:  # noqa: BLE001 - which() never fails normally
            continue
    return None


def _js_runtime_opts():
    """Build the yt-dlp 'js_runtimes' opt for the detected JS runtime.

    Newer yt-dlp enables ONLY Deno by default ('Only deno is enabled by
    default...'); a different runtime that exists on the system must be
    enabled explicitly, or extraction is slower and some formats may be
    missing. Safety: older yt-dlp versions ignore unknown params entirely,
    and unknown runtime names are filtered out against the installed
    yt-dlp's own supported set, so this opt is always safe to pass.
    """
    runtime = _detect_js_runtime()
    if not runtime:
        return {}
    if runtime == 'qjs':  # PATH binary name -> yt-dlp runtime key
        runtime = 'quickjs'
    try:
        from yt_dlp.globals import supported_js_runtimes
        if runtime not in supported_js_runtimes.value:
            return {}
    except Exception:  # noqa: BLE001 - older yt-dlp has no js_runtimes
        return {}
    return {'js_runtimes': {runtime: {}}}


# -----------------------------------------------------------------------------
# v2: yt-dlp update check (PyPI) - cached, background, offline-safe.
# -----------------------------------------------------------------------------
_PYPI_STATE = {'checked_at': 0.0, 'latest': None}
_PYPI_LOCK = threading.Lock()
_PYPI_TTL_OK = 3600.0    # a successful check is cached for an hour
_PYPI_TTL_FAIL = 600.0   # retry failed checks every 10 minutes
_UPDATE_CHECK_LOCK = threading.Lock()
_UPDATE_CHECK_RUNNING = False


def _latest_ytdlp_version():
    """Return the newest yt-dlp version on PyPI (cached), or None.

    Best-effort and offline-safe: any problem just keeps the last known
    answer. Results are cached, so this never spams PyPI.
    """
    now = time.time()
    with _PYPI_LOCK:
        ttl = _PYPI_TTL_OK if _PYPI_STATE['latest'] else _PYPI_TTL_FAIL
        if now - _PYPI_STATE['checked_at'] < ttl:
            return _PYPI_STATE['latest']
    try:
        req = urllib.request.Request(
            'https://pypi.org/pypi/yt-dlp/json',
            headers={'User-Agent': 'youtube-quality-downloader-companion'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        latest = (data.get('info') or {}).get('version')
    except Exception:  # noqa: BLE001 - offline / firewall: fine
        latest = None
    with _PYPI_LOCK:
        _PYPI_STATE['checked_at'] = now
        if latest:
            _PYPI_STATE['latest'] = latest
    return _PYPI_STATE['latest']


def _is_version_newer(current, latest):
    """True when `latest` is a higher version number than `current`.

    yt-dlp uses CalVer ('2026.11.23'); compare the numeric components and
    fall back to plain inequality when parsing fails.
    """
    if not current or not latest or current == latest:
        return False
    try:
        current_nums = [int(p) for p in re.findall(r'\d+', current)[:4]]
        latest_nums = [int(p) for p in re.findall(r'\d+', latest)[:4]]
        if current_nums and latest_nums:
            return latest_nums > current_nums
    except Exception:  # noqa: BLE001 - fall through to string compare
        pass
    return current != latest


def _kick_update_check():
    """Trigger a background PyPI version check (never blocks the caller).

    /health must answer fast (the extension pings it every second), so the
    actual network call runs in a daemon thread and /health only reports
    the cached value. Rate-limited: one check thread at a time.
    """
    global _UPDATE_CHECK_RUNNING
    with _PYPI_LOCK:
        ttl = _PYPI_TTL_OK if _PYPI_STATE['latest'] else _PYPI_TTL_FAIL
        if time.time() - _PYPI_STATE['checked_at'] < ttl:
            return  # cache is fresh - nothing to do
    with _UPDATE_CHECK_LOCK:
        if _UPDATE_CHECK_RUNNING:
            return
        _UPDATE_CHECK_RUNNING = True

    def _background():
        global _UPDATE_CHECK_RUNNING
        try:
            _latest_ytdlp_version()
        finally:
            with _UPDATE_CHECK_LOCK:
                _UPDATE_CHECK_RUNNING = False

    threading.Thread(target=_background, daemon=True,
                     name='yqd-update-check').start()


# =============================================================================
# SECTION 4 - Flask app, CORS policy and preflight (OPTIONS) handling
# =============================================================================
app = Flask(__name__)
try:
    # Keep JSON key order as inserted so responses read exactly like the
    # examples in CONTRACT.md (flask >= 3 exposes the JSON provider here).
    app.json.sort_keys = False
except Exception:  # noqa: BLE001 - cosmetic only, never fatal
    pass


@app.after_request
def _add_cors_headers(response):
    """Attach CORS headers to EVERY response (contract requirement).

    The extension's background service worker fetch()es this server from a
    chrome-extension:// origin, so without these headers the browser would
    block every call. OPTIONS preflights are forced to HTTP 204 (no body),
    which is the convention browsers expect for preflight answers.
    """
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    if request.method == 'OPTIONS':
        # Normalize: automatic Flask OPTIONS answers are 200; the contract
        # says preflights must be 204. Empty the body as well.
        response.status_code = 204
        response.set_data(b'')
    return response


# Explicit OPTIONS handlers so that even paths without a registered route
# answer preflights with 204 + CORS headers (after_request adds the headers).
@app.route('/', methods=['OPTIONS'])
def _cors_options_root():
    return ('', 204)


@app.route('/<path:rest_of_path>', methods=['OPTIONS'])
def _cors_options_any_path(rest_of_path):
    return ('', 204)


# JSON error pages for unmatched routes / wrong methods (keeps every response
# machine-readable for the extension instead of Werkzeug's HTML pages).
@app.errorhandler(404)
def _json_not_found(_exc):
    return jsonify({'ok': False, 'error': 'Not found'}), 404


@app.errorhandler(405)
def _json_method_not_allowed(_exc):
    return jsonify({'ok': False, 'error': 'Method not allowed'}), 405


# =============================================================================
# SECTION 5 - Small shared helpers
# =============================================================================
def _clean_str(value):
    """Return value as a stripped str, or '' for anything that is not a str.

    Protects every endpoint against a malformed JSON body (numbers, null,
    nested objects) without raising.
    """
    if isinstance(value, str):
        return value.strip()
    return ''


def _round_mb(num_bytes):
    """Convert a byte count to megabytes rounded to 1 decimal (or None)."""
    if not num_bytes:  # None, 0, missing -> no reliable size info
        return None
    try:
        return round(float(num_bytes) / 1e6, 1)
    except (TypeError, ValueError):
        return None


def _humanize_speed(speed):
    """Format a bytes-per-second float as e.g. '2.5MiB/s' (None if unknown)."""
    if speed is None:
        return None
    try:
        value = float(speed)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    units = ('B/s', 'KiB/s', 'MiB/s', 'GiB/s', 'TiB/s')
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            text = f'{value:.0f}' if unit == 'B/s' else f'{value:.1f}'
            return f'{text}{unit}'
        value /= 1024.0
    return None  # unreachable, but keeps linters happy


def _format_eta(seconds):
    """Format an ETA in seconds as 'MM:SS' (or 'H:MM:SS' past an hour)."""
    if seconds is None:
        return None
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return None
    if total < 0:
        return None
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{secs:02d}'
    return f'{minutes:02d}:{secs:02d}'


def _video_id_from_url(url):
    """Best-effort extraction of the 11-char YouTube id from a URL.

    Used to locate the finished file on disk (yt-dlp names files
    'Title [id].ext'). Returns None when the URL does not match a known
    YouTube pattern.
    """
    match = re.search(
        r'(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/|/v/)([A-Za-z0-9_-]{11})',
        url or '',
    )
    return match.group(1) if match else None


# Markers that indicate the failure is network/proxy/transport related rather
# than a YouTube-side problem (compared against the lower-cased message).
_NETWORK_MARKERS = (
    'urlopen error', 'getaddrinfo', 'name or service not known',
    'temporary failure', 'failed to resolve', 'connection refused',
    'connection reset', 'connection aborted', 'connection to server',
    'network is unreachable', 'timed out', 'timeout', 'unable to download',
    'no internet', 'tunnel connection failed', 'proxy', 'ssl',
    'certificate', 'http error 5', 'remote end closed', 'errno',
)

# Message returned for all network-flavoured failures (exact wording chosen
# so the extension can show it verbatim to the user).
_NETWORK_FRIENDLY = 'Could not fetch video info - check the URL or your network connection.'

# YouTube aggressively bot-checks datacenter/VPN IPs and asks for cookies.
# Map that to one short, actionable line instead of dumping the whole
# multi-paragraph yt-dlp advice text into the extension UI.
_BOTCHECK_MARKERS = (
    'sign in to confirm',
    'not a bot',
    'use --cookies',
    'cookies for the authentication',
)
_BOTCHECK_FRIENDLY = (
    'YouTube asked for sign-in verification (bot check). '
    'Fix: export your browser cookies to server/cookies.txt (Netscape format, '
    'see README - Troubleshooting) and restart the companion server, or try again later.'
)


def _friendly_error(exc):
    """Turn a yt-dlp exception into one short, human-readable line.

    1. Collapse any whitespace/newlines (DownloadError can embed cause
       chains) - this strips the traceback noise.
    2. Remove the leading 'ERROR: ' prefix yt-dlp adds.
    3. Remove the '[extractor] video_id: ' prefix.
    4. If the remaining text smells like a network problem, replace it with
       the standard friendly message from the contract.
    """
    message = ' '.join(str(exc).split()) or exc.__class__.__name__
    message = re.sub(r'^ERROR:\s*', '', message, flags=re.IGNORECASE)
    # e.g. '[youtube] dQw4w9WgXcQ: Video unavailable' -> 'Video unavailable'
    message = re.sub(r'^\[[^\]]+\]\s*[^:]{0,80}:\s*', '', message)
    lowered = message.lower()
    if any(marker in lowered for marker in _BOTCHECK_MARKERS):
        return _BOTCHECK_FRIENDLY
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return _NETWORK_FRIENDLY
    return message


# =============================================================================
# SECTION 5b - Player-client fallback chain
# =============================================================================
# YouTube serves some videos only to specific "player clients". When yt-dlp's
# default clients are rejected, the failure surfaces as 'This video is not
# available' even though the video plays fine in a browser. The fix (used by
# the yt-dlp community) is to retry extraction with a different player_client
# until one succeeds. All client names below are valid keys of
# yt_dlp.extractor.youtube._base.INNERTUBE_CLIENTS; unknown names are merely
# skipped by yt-dlp with a warning, so the chain stays safe across versions.
#
# Order rationale (v2.1, tuned from real-world user logs and benchmarks):
#   1. android/ios     -> native app clients: no JS runtime, no PO token, no
#                         web-page JS challenge. Measurably the FASTEST client
#                         and the proven fallback for 'This video is not
#                         available', so it now goes first to cut the
#                         'Loading video info...' wait to one fast attempt.
#   2. None            -> yt-dlp defaults (web clients; needed by some videos
#                         and for formats android may lack, e.g. 4K)
#   3. web_safari/web  -> webpage clients with a different session fingerprint
#   4. web_embedded/.. -> web_embedded handles embed age-gates; mweb/tv widen cover
#   5. android_vr      -> last resort (rejected on some sessions)
#
# A client that answers but returns a suspiciously small format list is
# treated as 'degraded' (some ISPs/IP reputations get a stub list from the
# native clients) and the chain continues - see _is_degraded_extraction().
_CLIENT_FALLBACKS = (
    {'youtube': {'player_client': ['android', 'ios']}},
    None,
    {'youtube': {'player_client': ['web_safari', 'web']}},
    {'youtube': {'player_client': ['web_embedded', 'mweb', 'tv']}},
    {'youtube': {'player_client': ['android_vr']}},
)

# A successful extraction whose tallest video format is below this height is
# considered degraded and not accepted as the final answer (the chain keeps
# looking for a better client). 480 is low enough that genuinely low-res
# uploads still match - and for those the best candidate is returned anyway.
_DEGRADED_MIN_HEIGHT = 480


def _max_height_of(info):
    """Tallest video format height in an info dict (0 when none exist)."""
    heights = [
        f.get('height')
        for f in ((info or {}).get('formats') or [])
        if isinstance(f, dict) and isinstance(f.get('height'), int)
    ]
    return max(heights) if heights else 0


def _is_degraded_extraction(info):
    """True when a client answered but with an unusually small format list.

    The android/ios native clients are the fastest, but on some networks
    YouTube serves them a stripped-down format list (only ~360p + storyboards).
    When that happens we keep the answer as a last-resort candidate and try
    the next client, so users never lose 4K/1080p just because android was
    faster to answer with a stub.
    """
    if not isinstance(info, dict):
        return True
    formats = info.get('formats') or []
    if not formats:
        return True
    return _max_height_of(info) < _DEGRADED_MIN_HEIGHT

# Errors of this flavour are worth retrying with a different player client.
# Network errors are NOT (no client fixes a broken connection).
_AVAILABILITY_MARKERS = (
    'not available', 'unavailable', 'private video', 'this video is private',
    'age', 'members-only', 'members only', 'sign in', 'confirm',
    'embedding is disabled', 'embed', 'geo', 'country', 'blocked',
    'premieres in', 'live event will begin', 'rent', 'purchase',
)

# Shown when every player client failed. Actionable, honest about limits.
_ALL_CLIENTS_FAILED_MSG = (
    'This video could not be extracted with any player client. It may be '
    'private, deleted, region-locked, age-restricted or members-only. If it '
    'plays in your browser: (1) run update_ytdlp.bat / update_ytdlp.sh to '
    'update yt-dlp - YouTube changes break old versions often; (2) export '
    'your browser cookies to server/cookies.txt and restart the server '
    '(fixes age-restricted and members-only videos); (3) install Deno '
    '(https://deno.com) - current yt-dlp needs a JavaScript runtime for the '
    'best availability.'
)

# v2: friendly message for playlist requests YouTube refuses to serve
# (Mixes/Radios are session-generated and cannot be extracted anonymously).
_PLAYLIST_MARKERS = (
    'playlist type is unviewable',
    'playlist is private',
    'playlist does not exist',
    'playlist is unavailable',
)
_PLAYLIST_FRIENDLY = (
    'YouTube would not share this playlist - it may be a Mix/Radio stream '
    '(those cannot be downloaded), private, or deleted. Try a regular '
    'playlist URL (youtube.com/playlist?list=...).'
)

# video_id -> extractor_args that previously worked for that video, so
# /download can start directly with the winning client instead of retrying.
_CLIENT_HINTS = {}
_CLIENT_HINTS_MAX = 500


def _remember_client_hint(video_id, extractor_args):
    """Cache the winning player-client config for a video (bounded dict)."""
    if not video_id:
        return
    if len(_CLIENT_HINTS) >= _CLIENT_HINTS_MAX:
        _CLIENT_HINTS.clear()
    if extractor_args is not None:
        _CLIENT_HINTS[video_id] = extractor_args


def _client_attempts(video_id):
    """Return the ordered list of extractor_args configs to try.

    If a previous request already found a working client for this video, it
    is tried first (skipping the default attempt), which removes the retry
    latency for videos known to need a specific client.
    """
    hint = _CLIENT_HINTS.get(video_id) if video_id else None
    attempts = []
    for args in _CLIENT_FALLBACKS:
        if args is hint:
            attempts.insert(0, args)
        elif args is not hint:
            attempts.append(args)
    return attempts


def _is_availability_error(exc):
    """True when the failure looks video/client-specific (worth a retry)."""
    lowered = ' '.join(str(exc).split()).lower()
    if any(marker in lowered for marker in _NETWORK_MARKERS):
        return False
    return any(marker in lowered for marker in _AVAILABILITY_MARKERS)


def _final_error_message(exc):
    """Best final user-facing message after all client attempts failed."""
    lowered = ' '.join(str(exc).split()).lower()
    if any(marker in lowered for marker in _BOTCHECK_MARKERS):
        return _BOTCHECK_FRIENDLY
    if any(marker in lowered for marker in _PLAYLIST_MARKERS):
        return _PLAYLIST_FRIENDLY
    if _is_availability_error(exc):
        return _ALL_CLIENTS_FAILED_MSG
    return _friendly_error(exc)


def _extract_with_fallback(url, base_opts, video_id=None):
    """extract_info(url, download=False) with player-client fallbacks.

    Returns (info, winning_extractor_args). Raises the last yt-dlp error if
    every attempt fails; network errors abort the chain immediately.

    v2.1: android/ios is tried first (fastest client). A successful attempt
    whose format list looks degraded (only tiny heights) is kept as a
    last-resort candidate while the chain keeps looking for a client that
    returns the full quality range.
    """
    last_exc = None
    best_candidate = None  # (info, extractor_args) with the tallest max height
    attempts = _client_attempts(video_id)
    for index, extractor_args in enumerate(attempts):
        opts = dict(base_opts)
        if extractor_args:
            opts['extractor_args'] = extractor_args
        label = ', '.join(extractor_args['youtube']['player_client']) if extractor_args else 'default'
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not _is_degraded_extraction(info):
                if index > 0:
                    log.info('Extraction succeeded with player client(s): %s', label)
                else:
                    log.debug('Extraction succeeded with player client(s): %s', label)
                return info, extractor_args
            # Degraded answer: remember it, but keep trying for a better one.
            if best_candidate is None or \
                    _max_height_of(info) > _max_height_of(best_candidate[0]):
                best_candidate = (info, extractor_args)
            log.info('Client(s) %s answered but the format list looks degraded '
                     '(max %sp); trying the next client.', label,
                     _max_height_of(info))
        except YTDLP_ERRORS as exc:
            last_exc = exc
            lowered = ' '.join(str(exc).split()).lower()
            if any(marker in lowered for marker in _BOTCHECK_MARKERS):
                # Bot-check: cookies fix it, not player clients - abort fast.
                raise
            if not _is_availability_error(exc):
                # Network style failures are not client-specific either.
                raise
            log.info('Extraction attempt %d/%d failed with client(s) %s: %s',
                     index + 1, len(attempts), label, _friendly_error(exc))
        # any other exception propagates to the caller (contract handling)
    if best_candidate is not None:
        log.info('All clients answered; using the least degraded result '
                 '(max %sp).', _max_height_of(best_candidate[0]))
        return best_candidate
    raise last_exc if last_exc else yt_dlp.utils.YoutubeDLError('Extraction failed')


class _QuietLogger:
    """Routes yt-dlp's own console logging through our tidy logger.

    Without this, yt-dlp prints raw 'ERROR: [youtube] ...' lines to stderr
    even with quiet=True. We already surface the meaningful error text
    through the API, so here everything is demoted to debug/info.
    """

    @staticmethod
    def _to_str(msg):
        return msg.decode('utf-8', 'replace') if isinstance(msg, bytes) else msg

    def debug(self, msg):
        log.debug('yt-dlp: %s', self._to_str(msg))

    def info(self, msg):
        log.debug('yt-dlp: %s', self._to_str(msg))

    def warning(self, msg):
        log.info('yt-dlp warn: %s', self._to_str(msg))

    def error(self, msg):
        log.info('yt-dlp error: %s', self._to_str(msg))


# =============================================================================
# SECTION 6 - Job state (in-memory) and pruning
# =============================================================================
# All access happens while holding JOBS_LOCK; the download thread, the
# progress hook and Flask request handlers all run in different threads.
JOBS_LOCK = threading.Lock()
JOBS = {}  # job_id -> job dict (see _create_job for the shape)


# =============================================================================
# SECTION 6b - Download worker pool (v2: parallel downloads + cancellation)
# =============================================================================
# A fixed pool of daemon workers pulls job ids off this queue. This caps
# concurrency at MAX_CONCURRENT_DOWNLOADS: every /download request just
# enqueues the job and returns instantly, but no more than
# MAX_CONCURRENT_DOWNLOADS yt-dlp downloads run at the same time
# (three since v2, six since v2.5).
JOB_QUEUE = queue.Queue()
_WORKERS_LOCK = threading.Lock()
_WORKERS_STARTED = False


class _JobCancelled(Exception):
    """Raised by the progress hook when the user cancels a running job."""


def _recompute_queue_positions_locked():
    """Refresh queue_position for every queued job (JOBS_LOCK must be held)."""
    queued = sorted(
        (j for j in JOBS.values() if j.get('state') == 'queued'),
        key=lambda j: j.get('created_at') or 0.0,
    )
    for index, job in enumerate(queued):
        job['queue_position'] = index + 1
    for job in JOBS.values():
        if job.get('state') != 'queued':
            job['queue_position'] = None


def _worker_loop(worker_index):
    """Pool worker body: pull job ids forever and run them one at a time."""
    while True:
        job_id = JOB_QUEUE.get()
        try:
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                claimable = (
                    job is not None
                    and job.get('state') == 'queued'
                    and not job.get('_cancel')
                )
                if claimable:
                    job['queue_position'] = None
                _recompute_queue_positions_locked()
            if not claimable:
                continue  # cancelled while queued (or vanished) - skip
            _run_job(job_id)
        except Exception:  # noqa: BLE001 - a worker must never die
            log.exception('Worker %d: unhandled error while running job %s',
                          worker_index + 1, job_id)
        finally:
            JOB_QUEUE.task_done()


def _ensure_workers():
    """Start the worker pool once (idempotent, safe to call from anywhere)."""
    global _WORKERS_STARTED
    with _WORKERS_LOCK:
        if _WORKERS_STARTED:
            return
        _WORKERS_STARTED = True
    for index in range(MAX_CONCURRENT_DOWNLOADS):
        threading.Thread(
            target=_worker_loop,
            daemon=True,
            name=f'yqd-worker-{index + 1}',
            args=(index,),
        ).start()
    log.info('Download pool ready: %d parallel slot(s)',
             MAX_CONCURRENT_DOWNLOADS)


def _is_job_cancelled(job_id):
    """True once the user requested cancellation for this job."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        return bool(job and job.get('_cancel'))


def _mark_job_cancelled(job_id, message):
    """Flip a queued/running job to state 'cancelled' and persist the record."""
    item = None
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None or job.get('state') in ('finished', 'cancelled'):
            return
        job['state'] = 'cancelled'
        job['error'] = message
        job['finished_at'] = time.time()
        job['_cancel'] = True
        job['queue_position'] = None
        item = _history_item_from_job(job)
        _prune_jobs_locked()
        _recompute_queue_positions_locked()
    if item:
        _append_history(item)
    # v2.3: the download died mid-flight - delete .part/.ytdl/.tmp partials,
    # .fNNN merge fragments and corrupt leftovers so the downloads folder
    # never shows broken files. Runs OUTSIDE JOBS_LOCK: _cleanup_job_files
    # only takes the lock itself, briefly, to read the fields it needs.
    _cleanup_job_files(job_id)
    log.info('Job %s cancelled: %s', job_id, message)


def _create_job(job_id, url, selector, mode, quality, title, video_id,
                subtitle=None):
    """Build a fresh job dict using exactly the /status field names.

    Keys starting with '_' are internal bookkeeping (never exposed by the
    API): the full request parameters (v2: kept on the job so the worker
    pool can run it later and Retry can re-submit it), best-guess video id,
    resolved output size, the resolved full output path (v2.2), the last
    filename seen by the progress hook and the cooperative-cancel flag.
    """
    return {
        'job_id': job_id,
        'state': 'queued',           # queued|downloading|processing|finished|error|cancelled
        'progress': 0,               # 0..100 (capped at 99.9 while running)
        'speed': None,               # human string like '2.5MiB/s' or None
        'eta': None,                 # 'MM:SS' string or None
        'downloaded_bytes': None,
        'total_bytes': None,
        'filename': None,            # final file name once finished
        'title': title or '',
        'mode': mode,                # 'video' | 'audio'
        'quality': quality or '',    # e.g. '720p' or 'MP3 320kbps'
        'error': None,
        'created_at': time.time(),
        'finished_at': None,
        # --- v2 public fields -------------------------------------------------
        'url': url,                  # source URL (Retry needs it)
        'selector': selector,        # yt-dlp format selector (Retry needs it)
        'subtitle': subtitle or None,  # subtitle lang to download/embed, or None
        'queue_position': None,      # 1-based position while waiting, else None
        # --- v2.3 fields -------------------------------------------------------
        'subtitle_file': None,       # sidecar .srt/.vtt path once resolved
        'started_at': None,          # worker start time (cleanup mtime guard)
        # --- internal, not part of the public status shape --------------------
        '_video_id': video_id,
        '_size_mb': None,
        '_filename_hint': None,
        '_filepath': None,           # v2.2: full resolved path once finished
        '_cancel': False,            # cooperative cancel flag (v2)
    }


def _prune_jobs_locked():
    """Drop the oldest finished/error/cancelled jobs once JOBS exceeds the cap.

    MUST be called with JOBS_LOCK already held (hence the _locked suffix).
    Active jobs (queued/downloading/processing) are never dropped.
    """
    if len(JOBS) <= JOBS_MAX_HISTORY:
        return
    finished = [
        (job_id, job)
        for job_id, job in JOBS.items()
        if job.get('state') in ('finished', 'error', 'cancelled')
    ]
    finished.sort(
        key=lambda pair: pair[1].get('finished_at') or pair[1].get('created_at') or 0.0
    )
    excess = len(JOBS) - JOBS_MAX_HISTORY
    for job_id, _job in finished[:excess]:
        JOBS.pop(job_id, None)
    if excess:
        log.info('Pruned %d old job(s) from the in-memory job table.', excess)


def _public_job(job):
    """Project a job dict onto the exact /status JSON shape from CONTRACT.md
    (internal underscore keys are dropped, 'ok': true is added)."""
    return {
        'ok': True,
        'job_id': job.get('job_id'),
        'state': job.get('state'),
        'progress': job.get('progress'),
        'speed': job.get('speed'),
        'eta': job.get('eta'),
        'downloaded_bytes': job.get('downloaded_bytes'),
        'total_bytes': job.get('total_bytes'),
        'filename': job.get('filename'),
        'title': job.get('title'),
        'mode': job.get('mode'),
        'quality': job.get('quality'),
        'error': job.get('error'),
        'created_at': job.get('created_at'),
        'finished_at': job.get('finished_at'),
        # --- v2 fields ---------------------------------------------------------
        'url': job.get('url'),
        'selector': job.get('selector'),
        'subtitle': job.get('subtitle'),
        'queue_position': job.get('queue_position'),
        # --- v2.2 fields (where the file was saved) ----------------------------
        'filepath': job.get('_filepath'),
        'download_dir': str(DOWNLOADS_DIR),
        # --- v2.3 field (subtitle sidecar next to the video, or None) ---------
        'subtitle_file': job.get('subtitle_file'),
    }


def _history_item_from_job(job):
    """Build a history entry (exact /history item shape from CONTRACT.md).

    v2: url/selector/subtitle are included so the UI 'Retry' button can
    re-submit an errored download without a fresh /formats round-trip.
    """
    return {
        'job_id': job.get('job_id'),
        'title': job.get('title'),
        'filename': job.get('filename'),
        'size_mb': job.get('_size_mb'),
        'mode': job.get('mode'),
        'quality': job.get('quality'),
        'state': job.get('state'),
        'finished_at': job.get('finished_at'),
        # --- v2 fields (Retry support) -----------------------------------------
        'url': job.get('url'),
        'selector': job.get('selector'),
        'subtitle': job.get('subtitle'),
        'error': job.get('error'),
        # --- v2.2 field (where the file was saved) -----------------------------
        'filepath': job.get('_filepath'),
        # --- v2.3 field (subtitle sidecar next to the video, or None) ---------
        'subtitle_file': job.get('subtitle_file'),
    }


# =============================================================================
# SECTION 7 - History persistence (server/history.json)
# =============================================================================
_HISTORY = None          # lazily loaded list of items, newest first
_HISTORY_LOCK = threading.Lock()  # serializes load/save across job threads


def _load_history():
    """Load history.json once, lazily; returns a list of dicts.

    Called under _HISTORY_LOCK. Any read/parse problem degrades to an empty
    history - persistence must never break downloading.
    """
    global _HISTORY
    if _HISTORY is not None:
        return _HISTORY
    items = []
    try:
        if HISTORY_PATH.exists():
            data = json.loads(HISTORY_PATH.read_text(encoding='utf-8'))
            if isinstance(data, list):
                items = [item for item in data if isinstance(item, dict)]
    except Exception as exc:  # noqa: BLE001 - history is best-effort
        log.warning('Could not load history file %s: %s', HISTORY_PATH, exc)
    _HISTORY = items
    return items


def _save_history(items):
    """Write the full history list to disk. Failures are logged only."""
    try:
        HISTORY_PATH.write_text(
            json.dumps(items, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
    except Exception as exc:  # noqa: BLE001 - persistence is best-effort
        log.warning('Could not persist history to %s: %s', HISTORY_PATH, exc)


def _append_history(item):
    """Insert one finished/errored job into the persisted history.

    Called once per finished/error event, from job threads. Newest item goes
    to the front; the list is capped at HISTORY_MAX entries.
    """
    with _HISTORY_LOCK:
        items = _load_history()
        items.insert(0, item)
        del items[HISTORY_MAX:]
        _save_history(items)


# =============================================================================
# SECTION 8 - yt-dlp progress hook (runs on the yt-dlp download thread)
# =============================================================================
def _make_progress_hook(job_id):
    """Build a yt-dlp progress hook bound to one job id.

    yt-dlp calls this hook many times per second while downloading, with dicts
    like {'status': 'downloading', 'downloaded_bytes': ..., 'total_bytes': ...,
    'speed': ..., 'eta': ..., 'filename': ...} and finally {'status': 'finished'}.
    Everything is wrapped so a hook bug can never kill the download thread.
    """
    def hook(d):
        try:
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job is None:
                    return  # job pruned/gone - nothing to update
                # v2.3: record the target filename BEFORE the cancel check.
                # When the user cancels before the first tick, the very next
                # tick would otherwise raise without ever storing the hint,
                # leaving the cancel-time cleanup with nothing to match.
                if d.get('filename'):
                    job['_filename_hint'] = d.get('filename')
                if job.get('_cancel'):
                    # Cooperative cancellation: abort the download the
                    # moment yt-dlp next reports progress.
                    raise _JobCancelled()
                status = d.get('status')
                if status == 'downloading':
                    job['state'] = 'downloading'
                    downloaded = d.get('downloaded_bytes')
                    # Prefer the exact total; fall back to the estimate.
                    total = d.get('total_bytes') or d.get('total_bytes_estimate')
                    job['downloaded_bytes'] = downloaded
                    job['total_bytes'] = total
                    try:
                        if downloaded is not None and total:
                            # Cap at 99.9% while still downloading: 100 is
                            # reserved for the real 'finished' event.
                            job['progress'] = min(
                                round(downloaded / total * 100, 1), 99.9
                            )
                        else:
                            job['progress'] = 0
                    except Exception:  # noqa: BLE001 - never trust hook data
                        job['progress'] = 0
                    job['speed'] = _humanize_speed(d.get('speed'))
                    job['eta'] = _format_eta(d.get('eta'))
                elif status == 'finished':
                    # Downloaded bytes are on disk; merging / MP3 conversion
                    # (post-processing) may still be running.
                    job['state'] = 'processing'
                    job['progress'] = 100
        except _JobCancelled:
            # Cancellation MUST propagate out of the hook - swallowing it
            # here would keep the download running forever.
            raise
        except Exception:  # noqa: BLE001 - the hook must never raise
            log.exception('Progress hook error for job %s', job_id)
    return hook


# =============================================================================
# SECTION 9 - Locating the finished file on disk
# =============================================================================
def _mtime_safe(path):
    """mtime of a path, 0.0 if the file vanished between listing and stat."""
    try:
        return path.stat().st_mtime
    except Exception:  # noqa: BLE001 - races are fine here
        return 0.0


def _resolve_output_file(hint, video_id):
    """Find the final output file for a finished job.

    Strategy (in priority order):
      1. If we have a filename hint from the progress hook, look for a file
         with the same base name but a DIFFERENT extension - that is what
         post-processors produce (e.g. 'Title [id].webm' -> 'Title [id].mp3',
         or the merged 'Title [id].mp4' replacing intermediate .fNNN files).
         yt-dlp's intermediate files use a '.fNNN' suffix before the extension,
         so that suffix is stripped from the hint stem before matching.
      2. Otherwise, if the hinted file itself still exists, use it.
      3. Otherwise, take the newest file in DOWNLOADS_DIR whose name contains
         '[video_id]' (yt-dlp's outtmpl embeds the id in brackets).
      4. None if everything failed (the status simply reports no filename).

    v2: when a subtitle was downloaded without ffmpeg, an .srt/.vtt file sits
    next to the video - media extensions always win the tie-break so the
    status/report points at the video, not the subtitle.

    Plain string matching is used on purpose: glob/fnmatch would treat the
    '[' ... ']' in yt-dlp file names as character classes.
    """
    skip_suffixes = ('.part', '.ytdl', '.tmp')  # partial/incomplete files
    media_exts = ('.mp4', '.mkv', '.webm', '.mp3', '.m4a', '.opus', '.wav',
                  '.flac', '.ogg', '.aac')

    def media_first(path):
        # Media files sort after subtitles via a 1/0 flag, newest mtime wins
        # inside each group.
        return (1 if path.suffix.lower() in media_exts else 0, _mtime_safe(path))

    if hint:
        try:
            hint_path = Path(hint)
            # v2.5: the hint may point at the file's location inside the
            # job's private temp dir (paths.temp) - yt-dlp moves the finished
            # file into the downloads dir under the SAME name, so try that
            # location first (a real post-processed rename, e.g. webm -> mp3,
            # is still found by the stem matching below).
            final_same_name = DOWNLOADS_DIR / hint_path.name
            if final_same_name.is_file():
                return final_same_name
            stem = hint_path.stem
            # 'Title [id].f140.m4a' -> stem 'Title [id].f140' -> 'Title [id]'
            stem = re.sub(r'\.f\d+$', '', stem)
            if stem:
                candidates = []
                for name in os.listdir(DOWNLOADS_DIR):
                    if name.endswith(skip_suffixes):
                        continue
                    # exact base-name match: stem followed by '.' + extension
                    if name.startswith(stem) and name[len(stem):len(stem) + 1] == '.' \
                            and name != hint_path.name:
                        full = DOWNLOADS_DIR / name
                        if full.is_file():
                            candidates.append(full)
                if candidates:
                    return max(candidates, key=media_first)
            if hint_path.is_file():
                return hint_path
        except Exception as exc:  # noqa: BLE001 - fall through to plan 3
            log.warning('Could not resolve output file from hint %r: %s', hint, exc)

    if not video_id and hint:
        # Last-ditch: recover the id embedded in the hinted file name.
        match = re.search(r'\[([A-Za-z0-9_-]{11})\]', hint)
        video_id = match.group(1) if match else None

    if video_id:
        try:
            tag = f'[{video_id}]'
            matches = []
            for name in os.listdir(DOWNLOADS_DIR):
                if name.endswith(skip_suffixes) or tag not in name:
                    continue
                full = DOWNLOADS_DIR / name
                if full.is_file():
                    matches.append(full)
            if matches:
                return max(matches, key=media_first)
        except Exception as exc:  # noqa: BLE001 - filename stays None
            log.warning('Could not find output file for video %s: %s', video_id, exc)

    return None


# -----------------------------------------------------------------------------
# v2.3 - subtitle sidecar resolution + leftover cleanup after cancel/failure
# -----------------------------------------------------------------------------
# Subtitle sidecar extensions yt-dlp can produce for the saved video.
_SUBTITLE_EXTS = ('.srt', '.vtt', '.ass', '.ssa', '.ttml')

# yt-dlp merge intermediates look like 'Title [id].f137.mp4' before ffmpeg
# merges them (together with e.g. 'Title [id].f251.weba') into the final file.
_FRAGMENT_PATTERN = re.compile(r'\.f\d+\.')


def _resolve_subtitle_file(video_id, hint=None):
    """Find a subtitle sidecar ('Title [id].en.srt') for a finished video.

    Mirrors _resolve_output_file's plain string matching on purpose (NO
    glob/fnmatch: the '[' ... ']' in yt-dlp file names would be treated as
    a character class there): the NEWEST file in DOWNLOADS_DIR whose name
    contains '[<video_id>]' - or, without a video id, whose name starts
    with the hinted base name - and whose extension is a subtitle format
    (.srt/.vtt/.ass/.ssa/.ttml). Returns the path as a str, or None when
    no sidecar exists.
    """
    tag = f'[{video_id}]' if video_id else None
    stem = None
    if hint:
        try:
            # 'Title [id].f137.mp4' -> 'Title [id]' (strip ext + fragment id)
            stem = re.sub(r'\.f\d+$', '', Path(hint).stem)
        except Exception:  # noqa: BLE001 - the hint is best-effort only
            stem = None
    if not tag and not stem:
        return None
    try:
        matches = []
        for name in os.listdir(DOWNLOADS_DIR):
            if not name.lower().endswith(_SUBTITLE_EXTS):
                continue
            if tag:
                if tag not in name:
                    continue
            elif not (stem and name.startswith(stem)
                      and name[len(stem):len(stem) + 1] == '.'):
                continue
            full = DOWNLOADS_DIR / name
            if full.is_file():
                matches.append(full)
        if matches:
            return str(max(matches, key=_mtime_safe))
    except Exception as exc:  # noqa: BLE001 - the sidecar is best-effort
        log.warning('Could not look for a subtitle sidecar for video %s: %s',
                    video_id, exc)
    return None


def _cleanup_job_files(job_id):
    """v2.3: delete the partial/fragment/corrupt leftovers of a dead job.

    Called after a job was marked 'cancelled' or 'error' so the downloads
    folder never shows broken files. A candidate file is anything in
    DOWNLOADS_DIR whose name contains '[<video_id>]' or starts with the
    hinted base name; a candidate is DELETED when it
      * is a partial download ('.part' / '.ytdl' / '.tmp'),
      * is an intermediate merge fragment ('Title [id].f137.mp4'),
      * is zero bytes (a corrupted empty output dies regardless of mtime),
      * or was modified since this job started (minus a 5 s grace). The
        mtime guard protects the COMPLETED output of an earlier successful
        download of the same video (older mtime) from being destroyed.
    Best effort only: never raises; the deleted count is logged at info
    level (silent when nothing matched). Jobs in state 'finished' are
    never cleaned up.
    """
    # Read the job fields under JOBS_LOCK, then do the (possibly slow)
    # filesystem work OUTSIDE the lock - deleting must never stall the
    # /status pollers, and holding the lock would risk deadlocks.
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None or job.get('state') == 'finished':
            return
        video_id = job.get('_video_id')
        hint = job.get('_filename_hint')
        started_at = job.get('started_at')
        state = job.get('state')

    tag = f'[{video_id}]' if video_id else None
    stem = None
    if hint:
        try:
            stem = re.sub(r'\.f\d+$', '', Path(hint).stem)
        except Exception:  # noqa: BLE001 - the hint is best-effort only
            stem = None

    # Grace window of 5 s around the start time protects files written by a
    # previous run of the same video that finished seconds earlier.
    cutoff = (started_at - 5.0) if isinstance(started_at, (int, float)) else None

    if not tag and not stem:
        # v2.3 fallback (cancel/abort before the first progress tick): no tag
        # and no hint is known, so match by yt-dlp's leftover signatures
        # instead - fresh *.part / *.ytdl / *.tmp / *.fNNN.* files created
        # since this job started. Files that another ACTIVE job is currently
        # writing (its own tag or hint stem matches) are never touched, and
        # completed media files are never touched here.
        if not cutoff:
            return
        try:
            with JOBS_LOCK:
                others = [
                    j for jid, j in JOBS.items()
                    if jid != job_id and j.get('state') in
                    ('queued', 'downloading', 'processing')
                ]
            protected = []
            for other in others:
                other_tag = (f"[{other.get('_video_id')}]"
                             if other.get('_video_id') else None)
                if other_tag:
                    protected.append(other_tag)
                other_hint = other.get('_filename_hint')
                if other_hint:
                    try:
                        protected.append(
                            re.sub(r'\.f\d+$', '', Path(other_hint).stem))
                    except Exception:  # noqa: BLE001 - best effort
                        pass
        except Exception:  # noqa: BLE001 - best effort
            return
        deleted_fallback = 0
        try:
            for name in os.listdir(DOWNLOADS_DIR):
                lower = name.lower()
                if not (lower.endswith(('.part', '.ytdl', '.tmp'))
                        or _FRAGMENT_PATTERN.search(name)):
                    continue
                if any(p and (p in name or name.startswith(p))
                       for p in protected):
                    continue
                full = DOWNLOADS_DIR / name
                try:
                    if not full.is_file() or full.stat().st_mtime < cutoff:
                        continue
                    full.unlink()
                    deleted_fallback += 1
                except Exception:  # noqa: BLE001 - vanished or undeletable
                    continue
        except Exception as exc:  # noqa: BLE001 - the folder may be gone
            log.warning('Could not sweep %s for leftovers of job %s: %s',
                        DOWNLOADS_DIR, job_id, exc)
        if deleted_fallback:
            log.info('Job %s (%s): fallback sweep cleaned up %d partial '
                     'file(s) in %s', job_id, state, deleted_fallback,
                     DOWNLOADS_DIR)
        return

    deleted = 0
    try:
        names = os.listdir(DOWNLOADS_DIR)
    except Exception as exc:  # noqa: BLE001 - the folder may be gone
        log.warning('Could not list %s to clean up job %s: %s',
                    DOWNLOADS_DIR, job_id, exc)
        return

    # v2.5 duplicate guard: when ANOTHER job in the registry targets the
    # same video (same [id] tag or same hint stem), completed non-empty
    # media files of this dead job may actually be THAT job's output - a
    # failed duplicate used to delete the winner's finished mp4 because
    # both share the tag and the file mtime counts as "fresh". Partials,
    # fragments and zero-byte files are still always removed.
    # Only jobs whose lifetime overlaps this one count as possible owners:
    # still-active jobs, and jobs that finished at/after this job's start
    # (minus the same 5 s grace as `cutoff`). Long-dead jobs of the same
    # video must never block the cleanup of a fresh broken output.
    with JOBS_LOCK:
        duplicate_tags = set()
        duplicate_stems = set()
        for other_id, other in JOBS.items():
            if other_id == job_id or not isinstance(other, dict):
                continue
            other_active = other.get('state') in (
                'queued', 'downloading', 'processing')
            other_finished = other.get('finished_at')
            # Precise ownership overlap: the other job is still running, or
            # it finished at/after THIS job started (its output file could
            # have been written while this job was alive).
            overlaps = other_active or (
                isinstance(other_finished, (int, float))
                and isinstance(started_at, (int, float))
                and other_finished >= started_at
            )
            if not overlaps:
                continue
            other_vid = other.get('_video_id')
            if other_vid:
                duplicate_tags.add(f'[{other_vid}]')
            other_hint = other.get('_filename_hint')
            if other_hint:
                try:
                    duplicate_stems.add(re.sub(r'\.f\d+$', '', Path(other_hint).stem))
                except Exception:  # noqa: BLE001 - best effort
                    pass

    for name in names:
        if tag:
            if tag not in name:
                continue
        elif not (stem and name.startswith(stem)
                  and name[len(stem):len(stem) + 1] == '.'):
            continue
        full = DOWNLOADS_DIR / name
        try:
            if not full.is_file():
                continue
            stat = full.stat()
        except Exception:  # noqa: BLE001 - vanished between list and stat
            continue
        lower = name.lower()
        partial = lower.endswith(('.part', '.ytdl', '.tmp'))
        fragment = bool(_FRAGMENT_PATTERN.search(name))
        empty = stat.st_size == 0
        fresh = cutoff is not None and stat.st_mtime >= cutoff
        if not (partial or fragment or empty or fresh):
            continue  # completed file of an earlier download - keep it
        # v2.5: a complete, non-empty media file (not .part, no .fNNN) that
        # another job could own is NEVER deleted by this dead job.
        if (not (partial or fragment or empty)
                and (any(t and t in name for t in duplicate_tags)
                     or any(s and name.startswith(s)
                            and name[len(s):len(s) + 1] == '.'
                            for s in duplicate_stems))):
            continue
        try:
            full.unlink()
            deleted += 1
        except Exception as exc:  # noqa: BLE001 - deletion is best-effort
            log.warning('Could not delete leftover file %s of job %s: %s',
                        full, job_id, exc)
    if deleted:
        log.info('Job %s (%s): cleaned up %d leftover/partial file(s) in %s',
                 job_id, state, deleted, DOWNLOADS_DIR)
    # v2.5: the job's private yt-dlp temp dir (.part files / fragments) is
    # pure junk once the job is dead - remove it entirely.
    _remove_job_temp_dir(job_id)


# =============================================================================
# SECTION 10 - The download job itself (runs in a daemon thread)
# =============================================================================
# v2.5: every job downloads its intermediates (.part files, HLS fragments,
# merge inputs) into a PRIVATE temp dir under the downloads dir, so two
# concurrent jobs for the same video can never write the same .part file.
# yt-dlp moves the finished file into the downloads dir itself and deletes
# the intermediates; the (usually empty) dir is swept after the job ends.
def _job_temp_dir(job_id):
    """Private yt-dlp temp dir for one job: <downloads>/.yqd-tmp-<job_id>."""
    return DOWNLOADS_DIR / ('.yqd-tmp-' + str(job_id))


def _remove_job_temp_dir(job_id):
    """Delete the job's private temp dir (best effort, never raises)."""
    try:
        shutil.rmtree(_job_temp_dir(job_id), ignore_errors=True)
    except Exception:  # noqa: BLE001 - cleanup is best effort
        pass


def _fail_job(job_id, message):
    """Mark a job as errored, stamp finished_at, persist to history."""
    item = None
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return
        job['state'] = 'error'
        job['error'] = message
        job['finished_at'] = time.time()
        item = _history_item_from_job(job)
        _prune_jobs_locked()
    if item:
        _append_history(item)
    # v2.3: a failed download leaves the same broken leftovers behind as a
    # cancelled one - clean them up (best effort, never raises).
    _cleanup_job_files(job_id)
    log.info('Job %s failed: %s', job_id, message)


def _finish_job(job_id, video_id):
    """Mark a job as finished, resolve the output file, persist to history."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return
        hint = job.get('_filename_hint')

    out_path = _resolve_output_file(hint, video_id)
    # v2.3: also locate a subtitle sidecar ('Title [id].en.srt') - it is
    # reported by /status, /jobs and history next to the video file.
    subtitle_path = _resolve_subtitle_file(video_id, hint)
    filename = out_path.name if out_path else None
    size_mb = None
    if out_path:
        try:
            size_mb = round(out_path.stat().st_size / 1e6, 1)
        except Exception:  # noqa: BLE001 - file may have vanished already
            size_mb = None

    item = None
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return
        job['state'] = 'finished'
        job['progress'] = 100
        job['finished_at'] = time.time()
        job['filename'] = filename
        job['_size_mb'] = size_mb
        # v2.2: remember WHERE the file was saved (full path or None).
        job['_filepath'] = str(out_path) if out_path else None
        # v2.3: subtitle sidecar path (None when there is none).
        job['subtitle_file'] = subtitle_path
        item = _history_item_from_job(job)
        _prune_jobs_locked()
    if item:
        _append_history(item)
    # v2.5: the finished file was moved out of the private temp dir by
    # yt-dlp; sweep the (usually empty) dir. Safe while a subtitle sidecar
    # thread is still running - yt-dlp recreates the dir on demand.
    _remove_job_temp_dir(job_id)
    log.info('Job %s finished: %s', job_id, filename or '(file name unknown)')


def _subtitle_lang_variants(lang):
    """Build the yt-dlp 'subtitleslangs' list for a requested language.

    YouTube sometimes serves a caption track only under the plain base code
    while the user asked for a regional/variant code (or vice versa):
    'ar-orig' also exists as 'ar', 'pt-BR' also as 'pt', and auto-caption
    keys are frequently only the base code. Returning [requested, base]
    makes yt-dlp download whichever of the two actually exists (missing
    ones are silently ignored by it) - without this, requested captions
    could silently not download at all. Deduplicated with the order
    preserved: the requested code always wins when both tracks exist.
    """
    variants = []
    code = (lang or '').strip()
    if code:
        variants.append(code)
    if '-' in code:
        base = code.split('-', 1)[0]
        if base and base not in variants:
            variants.append(base)
    return variants


def _fetch_subtitle_sidecar(job_id, video_id, subtitle, url):
    """v2.3: download ONLY the subtitle as a sidecar next to the video.

    A second tiny yt-dlp pass (skip_download) after a successful video
    download: even when the chosen track was already embedded into the mp4
    (ffmpeg present), a 'Title [id].<lang>.srt' sidecar also sits next to
    the file so every player (VLC auto-load) shows subtitles. When ffmpeg
    is absent this sidecar is the only subtitle anyway.

    v2.5 fixes (this pass used to fail much more often than the main
    download because it ran with bare-bones options):
      * it now reuses the same session plumbing as every other extraction -
        cookies (server/cookies.txt) via _apply_cookies(), the detected JS
        runtime via _js_runtime_opts() and the bundled FFmpeg location via
        _ffmpeg_location_opt() - so YouTube's bot check no longer kills the
        second pass on sessions where the main download worked;
      * it reuses the player client remembered for this video (read-only
        lookup in _CLIENT_HINTS; the dict is shared, so it is copied, never
        mutated);
      * 'subtitleslangs' includes the base-code fallback variant (see
        _subtitle_lang_variants) because auto-caption keys are often only
        available as the base code;
      * when FFmpeg is available the pass adds FFmpegSubtitlesConvertor so
        auto-caption tracks (which YouTube ships as WebVTT only, with no
        native .srt format) are converted into a proper .srt sidecar.

    Since v2.5 this runs in a daemon thread instead of on the download
    worker, so it must stay best effort by contract: any problem is logged
    as a warning and never fails the (already finished) job; the found path
    is stored on the job as 'subtitle_file' - skipped when the record was
    already pruned from JOBS before the thread finished.
    """
    opts2 = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'writesubtitles': True,
        'writeautomaticsub': True,   # auto-generated captions must work too
        'subtitleslangs': _subtitle_lang_variants(subtitle),
        'subtitlesformat': 'srt/vtt/best',
        # v2.5: relative outtmpl + the job's private temp dir (same reason
        # as _run_job - concurrent same-video passes must not share .part
        # files); finals land in the downloads dir either way.
        'outtmpl': '%(title).150B [%(id)s].%(ext)s',
        'paths': {'home': str(DOWNLOADS_DIR), 'temp': str(_job_temp_dir(job_id))},
    }
    # v2.5: same session plumbing as the main download pass (cookies, JS
    # runtime, bundled FFmpeg) - without these the second extraction pass
    # often dies on YouTube's bot check and no sidecar is ever written.
    _apply_cookies(opts2)
    opts2.update(_js_runtime_opts())
    opts2.update(_ffmpeg_location_opt())
    # Reuse the player client that worked for this video before (read-only
    # hint lookup; copy the shared two-level dict so yt-dlp can never
    # mutate the cache entry).
    hint = _CLIENT_HINTS.get(video_id) if video_id else None
    if isinstance(hint, dict):
        opts2['extractor_args'] = {
            key: (dict(value) if isinstance(value, dict) else value)
            for key, value in hint.items()
        }
    if ffmpeg_available():
        # Auto captions have no native .srt format on YouTube (WebVTT
        # only); without this post-processor yt-dlp writes
        # 'Title [id].<lang>.vtt' instead of a player-friendly .srt
        # sidecar. Same string-key style as FFmpegEmbedSubtitle above.
        opts2.setdefault('postprocessors', []).append(
            {'key': 'FFmpegSubtitlesConvertor', 'format': 'srt'}
        )
    # v2.5: the main download pass usually already saved the caption file
    # (writesubtitles=True downloads it as a side effect of the video). If
    # it is already on disk, skip the second network pass entirely - one
    # less extraction keeps the queue fast and avoids YouTube round-trips.
    # The job's filename hint (if any) lets the stem-based match work even
    # without a video id (non-YouTube extractors).
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        hint = job.get('_filename_hint') if job is not None else None
    existing = _resolve_subtitle_file(video_id, hint)
    if existing:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None and not job.get('subtitle_file'):
                job['subtitle_file'] = existing
        log.info('Job %s: subtitle sidecar already saved by the main pass: '
                 '%s', job_id, existing)
        return
    try:
        with yt_dlp.YoutubeDL(opts2) as ydl:
            ydl.download([url])
        sidecar = _resolve_subtitle_file(video_id, hint)
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            # v2.5: only EVER upgrade the job's sidecar path - writing None
            # here would clobber the path _finish_job already resolved (and
            # race with it, since this thread runs after 'finished').
            if job is not None and sidecar:
                job['subtitle_file'] = sidecar
        if sidecar:
            log.info('Job %s: subtitle sidecar saved next to the video: %s',
                     job_id, sidecar)
        elif not (job is not None and job.get('subtitle_file')):
            log.warning('Job %s: subtitle fetch pass ran but no %s subtitle '
                        'file was found for video %s.', job_id, subtitle,
                        video_id)
    except Exception as exc:  # noqa: BLE001 - never fail a finished job
        log.warning('Job %s: subtitle sidecar fetch failed (ignored): %s',
                    job_id, exc)


# v2.5: light cap for in-flight subtitle sidecar threads. They are only
# spawned when a job actually requested a subtitle, so the cap is generous;
# it exists purely so a giant playlist of subtitle jobs cannot pile up
# unbounded threads when YouTube extraction hangs for every one of them.
_SIDECAR_LOCK = threading.Lock()
_SIDECAR_ACTIVE = 0
_SIDECAR_MAX_ACTIVE = 12
_SIDECAR_THREAD_NAME = 'yqd-subtitle-sidecar'


def _spawn_subtitle_sidecar(job_id, video_id, subtitle, url):
    """Start _fetch_subtitle_sidecar in a daemon thread (v2.5).

    The download worker must not wait for the second yt-dlp extraction
    pass: it used to run synchronously at the end of _run_job (AFTER
    _finish_job) and kept a worker slot busy for the whole pass, which
    slowed the entire queue. Returns True when the thread was started,
    False when the light concurrency cap was already exhausted - the
    sidecar is best effort and is then simply skipped (the main download
    pass still embedded/saved the subtitle itself).
    """
    global _SIDECAR_ACTIVE
    with _SIDECAR_LOCK:
        if _SIDECAR_ACTIVE >= _SIDECAR_MAX_ACTIVE:
            log.warning('Job %s: %d subtitle sidecar threads already in '
                        'flight; skipping the sidecar pass (best effort).',
                        job_id, _SIDECAR_ACTIVE)
            return False
        _SIDECAR_ACTIVE += 1

    def _sidecar_target():
        global _SIDECAR_ACTIVE
        try:
            _fetch_subtitle_sidecar(job_id, video_id, subtitle, url)
        except Exception:  # noqa: BLE001 - the thread itself must never die
            log.exception('Job %s: subtitle sidecar thread crashed '
                          '(ignored)', job_id)
        finally:
            with _SIDECAR_LOCK:
                _SIDECAR_ACTIVE -= 1

    try:
        threading.Thread(target=_sidecar_target, daemon=True,
                         name=_SIDECAR_THREAD_NAME).start()
        return True
    except Exception as exc:  # noqa: BLE001 - the sidecar is best-effort
        with _SIDECAR_LOCK:
            _SIDECAR_ACTIVE -= 1
        log.warning('Job %s: could not start the subtitle sidecar thread '
                    '(ignored): %s', job_id, exc)
        return False


def _parse_audio_request(quality):
    """Map a UI audio quality label to (ffmpeg codec, bitrate or None).

    Recognised labels (produced by _build_formats' audio entries):
      'MP3 128kbps' / 'MP3 192kbps' / 'MP3 320kbps' -> ('mp3', '128'|'192'|'320')
      any 'wav'    -> ('wav', None)
      any 'opus'   -> ('opus', None)
      any 'm4a'/'aac' -> ('m4a', None)
      'Original audio (...)' or empty -> (None, None)
    (None, None) means: keep the original audio stream, no conversion.
    """
    q = (quality or '').lower()
    if not q or 'original' in q:
        return None, None
    if 'mp3' in q:
        digits = re.findall(r'(128|192|320)', q)
        return 'mp3', (digits[0] if digits else '192')
    if 'wav' in q:
        return 'wav', None
    if 'opus' in q:
        return 'opus', None
    if 'm4a' in q or 'aac' in q:
        return 'm4a', None
    return None, None


def _sanitize_selector(selector, mode, ffmpeg_available):
    """Make a client-supplied format selector safe for THIS machine.

    Without ffmpeg a 'bestvideo+bestaudio' selector would download TWO
    separate files (they cannot be merged), so it is rewritten to the
    progressive equivalent 'best[height<=H]/best'. With ffmpeg the selector
    passes through unchanged. Used by /download so batch/playlist jobs
    (which build selectors without a per-video /formats call) stay correct.
    """
    if mode != 'video' or ffmpeg_available or '+' not in (selector or ''):
        return selector
    heights = re.findall(r'height<=(\d+)', selector)
    height = heights[0] if heights else None
    return f'best[height<={height}]/best' if height else 'best/best'


def _run_job(job_id):
    """Pool worker body: run one yt-dlp download from start to end.

    Contract for this function:
      * never raises (everything is wrapped - a dead-but-silent thread is the
        worst outcome for the user, so every failure becomes job state 'error');
      * updates JOBS[job_id] via the progress hook while running;
      * on success, failure or cancellation, appends one entry to the
        persisted history;
      * all request parameters (url/selector/mode/quality/title/subtitle)
        are read from the job record itself (v2 worker pool).
    """
    video_id = None
    try:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is None:
                log.warning('Job %s vanished before its thread started.', job_id)
                return
            job['state'] = 'downloading'
            job['started_at'] = time.time()  # v2.3: used by the cleanup guard
            video_id = job.get('_video_id')
            url = job.get('url')
            selector = job.get('selector')
            mode = job.get('mode')
            quality = job.get('quality')
            subtitle = job.get('subtitle')

        # v2.2: one check for both the system PATH and the auto-installed
        # bundled build (the local is named has_ffmpeg so it cannot shadow
        # the ffmpeg_available() helper).
        has_ffmpeg = ffmpeg_available()

        # --- yt-dlp options ------------------------------------------------
        # outtmpl: '<title up to 150 bytes> [<video id>].<ext>' inside the
        # downloads dir - the id makes the file findable later (Section 9).
        # v2.5: outtmpl is RELATIVE to paths.home (an absolute outtmpl would
        # override paths and defeat the temp dir). Every job gets its OWN
        # temp dir so two jobs for the SAME video queued at once (popup batch
        # + panel retry, two tabs, ...) can never collide on shared .part /
        # fragment files ("The downloaded file is empty" crashes seen under
        # the 6-slot pool); finals are moved into the downloads dir by
        # yt-dlp as before.
        opts = {
            'quiet': True,
            'no_warnings': True,
            'noplaylist': True,
            'retries': 3,
            'socket_timeout': 30,
            'outtmpl': '%(title).150B [%(id)s].%(ext)s',
            'paths': {'home': str(DOWNLOADS_DIR), 'temp': str(_job_temp_dir(job_id))},
            'progress_hooks': [_make_progress_hook(job_id)],
            'logger': _QuietLogger(),
        }
        # Same JS-runtime enablement as /formats (see _js_runtime_opts).
        opts.update(_js_runtime_opts())
        # v2.2: when only the bundled FFmpeg exists (auto-installed into
        # server/bin), point yt-dlp at it so stream merging works.
        opts.update(_ffmpeg_location_opt())
        _apply_cookies(opts)
        if mode == 'video':
            # The selector comes straight from the /formats response, e.g.
            # 'bestvideo[height<=1080]+bestaudio/best[height<=1080]'.
            opts['format'] = selector
            # '+' means two streams will be merged into one file; ffmpeg
            # (when present) is asked to produce a universally playable mp4.
            if has_ffmpeg and '+' in selector:
                opts['merge_output_format'] = 'mp4'
            if subtitle:
                # v2: fetch the chosen subtitle track alongside the video.
                # With ffmpeg it is embedded into the mp4 (yt-dlp converts
                # to mov_text automatically); without ffmpeg the .srt file
                # is simply saved next to the video.
                opts['writesubtitles'] = True
                # v2.3: REQUIRED for auto-generated captions - most YouTube
                # videos only ship automatic_captions, and without this flag
                # yt-dlp silently downloads nothing for an auto track (the
                # 'no subtitles playable in VLC' bug). When a manual track
                # also exists for the language, yt-dlp still prefers the
                # manual one.
                opts['writeautomaticsub'] = True
                # v2.5: request fallback variants too ('ar-orig' also tries
                # 'ar', 'pt-BR' also tries 'pt') - YouTube auto-caption keys
                # are sometimes only available under the plain base code,
                # which made requested captions silently not download.
                opts['subtitleslangs'] = _subtitle_lang_variants(subtitle)
                opts['subtitlesformat'] = 'srt/vtt/best'
                if has_ffmpeg:
                    opts.setdefault('postprocessors', []).append(
                        {'key': 'FFmpegEmbedSubtitle'}
                    )
        elif mode == 'audio':
            # Always grab the best audio-only stream; conversion to the
            # requested codec (MP3 128/192/320, WAV, Opus, M4A) happens via
            # the FFmpegExtractAudio post-processor ('key' string - never
            # imported directly). 'Original audio' means no conversion.
            opts['format'] = 'bestaudio'
            if has_ffmpeg:
                codec, bitrate = _parse_audio_request(quality)
                if codec:
                    postprocessor = {
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': codec,
                    }
                    if bitrate:
                        postprocessor['preferredquality'] = bitrate
                    opts['postprocessors'] = [postprocessor]

        # --- the actual download, with player-client fallback ---------------
        # Same idea as /formats: when the default clients refuse the video
        # ('This video is not available'), retry with progressively different
        # player clients until one accepts it. A client known to work for
        # this video (cached by /formats) is tried first.
        log.info('Job %s downloading (mode=%s, quality=%s): %s',
                 job_id, mode, quality, url)
        last_exc = None
        succeeded = False
        attempts = _client_attempts(video_id)
        for index, extractor_args in enumerate(attempts):
            if _is_job_cancelled(job_id):
                _mark_job_cancelled(job_id, 'Cancelled by user.')
                return
            attempt_opts = dict(opts)
            if extractor_args:
                attempt_opts['extractor_args'] = extractor_args
            label = (', '.join(extractor_args['youtube']['player_client'])
                     if extractor_args else 'default')
            try:
                with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                    ydl.download([url])
                succeeded = True
                _remember_client_hint(video_id, extractor_args)
                if extractor_args:
                    log.info('Job %s: download succeeded with player client(s): %s',
                             job_id, label)
                break
            except YTDLP_ERRORS as exc:
                if _is_job_cancelled(job_id):
                    # Cancelled mid-download: the hook raised and yt-dlp
                    # surfaced it - record 'cancelled', not 'error'.
                    _mark_job_cancelled(job_id, 'Cancelled by user.')
                    return
                last_exc = exc
                lowered = ' '.join(str(exc).split()).lower()
                if any(marker in lowered for marker in _BOTCHECK_MARKERS):
                    raise  # cookies fix bot-checks, clients do not
                if not _is_availability_error(exc):
                    raise  # network errors are not client-specific either
                log.info('Job %s: attempt %d/%d with client(s) %s failed: %s',
                         job_id, index + 1, len(attempts), label,
                         _friendly_error(exc))
            except _JobCancelled:
                _mark_job_cancelled(job_id, 'Cancelled by user.')
                return

        # yt_dlp raises DownloadError on failure (ignoreerrors is off), so
        # reaching this point with succeeded=True means success.
        if succeeded:
            _finish_job(job_id, video_id)
            # v2.3: fetch a subtitle sidecar next to the video (VLC
            # auto-loads 'Title [id].<lang>.srt'); best effort, never fails
            # the job. v2.5: it runs in a short-lived background daemon
            # thread instead of here - the second yt-dlp extraction pass
            # used to block this worker slot for its whole duration and
            # slowed the whole queue down, so the worker now picks the next
            # queued job immediately. The thread is only started when a
            # subtitle was requested and is capped by _SIDECAR_MAX_ACTIVE
            # against thread-per-job explosion. The job record may already
            # have been pruned from JOBS by the time the thread finishes -
            # _fetch_subtitle_sidecar re-reads it under JOBS_LOCK and
            # simply skips the update in that case.
            if subtitle:
                _spawn_subtitle_sidecar(job_id, video_id, subtitle, url)
        elif _is_job_cancelled(job_id):
            _mark_job_cancelled(job_id, 'Cancelled by user.')
        else:
            _fail_job(job_id,
                      _final_error_message(last_exc) if last_exc
                      else 'Download failed for an unknown reason.')

    except _JobCancelled:
        _mark_job_cancelled(job_id, 'Cancelled by user.')
    except YTDLP_ERRORS as exc:
        # Known yt-dlp failure: friendly message, no traceback noise.
        if _is_job_cancelled(job_id):
            _mark_job_cancelled(job_id, 'Cancelled by user.')
            return
        _fail_job(job_id, _friendly_error(exc))
    except Exception as exc:  # noqa: BLE001 - last-resort safety net
        # Unexpected bug: still surface it as a job error so the extension
        # never sees a job stuck in 'downloading' forever.
        if _is_job_cancelled(job_id):
            _mark_job_cancelled(job_id, 'Cancelled by user.')
            return
        log.exception('Job %s crashed unexpectedly', job_id)
        _fail_job(job_id, str(exc))


# =============================================================================
# SECTION 11 - Building the /formats quality list
# =============================================================================
def _estimate_bytes(fmt, duration):
    """Best-effort byte size for one yt-dlp format dict (None when hopeless).

    Priority: exact filesize -> filesize_approx -> bitrate estimate from
    'tbr' (kilobits/s) times the video duration:  kbps * 1000/8 * seconds.
    The estimate is what makes video rows show a size in MB even when the
    player client does not include exact file sizes (the reported cause of
    the 'size n/a' issue).
    """
    if not isinstance(fmt, dict):
        return None
    size = fmt.get('filesize') or fmt.get('filesize_approx')
    if size:
        try:
            return float(size)
        except (TypeError, ValueError):
            pass
    tbr = fmt.get('tbr')
    if tbr and duration:
        try:
            return float(tbr) * 125.0 * float(duration)  # kbps -> bytes/s
        except (TypeError, ValueError):
            return None
    return None


# WAV re-encodes to uncompressed CD-quality PCM: 44100 Hz * 2 channels * 2 bytes.
_WAV_BYTES_PER_SECOND = 176400.0


def _build_formats(info, ffmpeg_available):
    """Turn a yt-dlp info dict into (formats_list, audio_list).

    Pure helper (no I/O) so it can be unit-tested without network access.
    Rules from CONTRACT.md:
      * one video entry per distinct height, sorted by height DESC;
      * for each height the "best" format wins: prefer mp4, then higher tbr,
        then higher fps;
      * filesize_mb is the exact stream size when the client provides one,
        otherwise a bitrate x duration estimate (v2.1); for merged downloads
        the best audio stream's size is added on top;
      * selectors depend on ffmpeg: with ffmpeg use DASH-style
        'bestvideo[height<=H]+bestaudio/best[height<=H]', without ffmpeg fall
        back to a single progressive format 'best[height<=H]/best';
      * v2.2: without ffmpeg, video entries above 720p carry
        'needs_ffmpeg': True (the server auto-installs FFmpeg for them);
      * audio entries: MP3 128/192/320kbps + WAV + Opus + M4A (ffmpeg only)
        and the original best audio stream; every size is estimated for the
        OUTPUT of the conversion (v2.1 - so MP3 320 > MP3 192 > MP3 128).
    """
    all_formats = info.get('formats') or []
    duration = info.get('duration')  # seconds; None for live streams

    # Video candidates: real video streams with a known height. Storyboard
    # (thumbnail-strip) pseudo-formats are excluded - they carry tiny heights
    # like 90p and must never appear as quality buttons.
    video_candidates = [
        f for f in all_formats
        if isinstance(f, dict)
        and f.get('vcodec') not in (None, 'none')
        and f.get('height')
        and f.get('ext') != 'mhtml'
        and 'storyboard' not in str(f.get('format_note') or '').lower()
    ]
    # Audio-only candidates (vcodec is literally 'none' for audio streams).
    audio_candidates = [
        f for f in all_formats
        if isinstance(f, dict)
        and f.get('acodec') not in (None, 'none')
        and f.get('vcodec') == 'none'
    ]

    # Best audio = audio-only stream with the highest bitrate.
    best_audio = None
    if audio_candidates:
        best_audio = max(audio_candidates, key=lambda f: f.get('tbr') or 0)
    audio_bytes = _estimate_bytes(best_audio, duration) if best_audio else None
    audio_mb = _round_mb(audio_bytes)

    # Group video candidates by height, pick the best format per height.
    by_height = {}
    for fmt in video_candidates:
        by_height.setdefault(fmt['height'], []).append(fmt)

    formats_out = []
    for height, group in by_height.items():
        # Sorting key: mp4 first, then bitrate, then frame rate.
        best = max(group, key=lambda f: (
            1 if f.get('ext') == 'mp4' else 0,
            f.get('tbr') or 0,
            f.get('fps') or 0,
        ))
        video_bytes = _estimate_bytes(best, duration)
        estimated = video_bytes is not None and not (
            best.get('filesize') or best.get('filesize_approx'))
        # When ffmpeg merges video + audio, the file will also contain the
        # audio stream - add its size to the estimate when both are known and
        # the chosen video stream does not already carry audio (progressive).
        carries_audio = best.get('acodec') not in (None, 'none')
        if (ffmpeg_available and best_audio is not None and not carries_audio
                and video_bytes and audio_bytes):
            video_bytes = video_bytes + audio_bytes
            estimated = estimated or (
                best_audio.get('filesize') or best_audio.get('filesize_approx')
                ) is None
        video_mb = _round_mb(video_bytes)
        fps = best.get('fps')
        # yt-dlp reports fps as float (e.g. 25.0); CONTRACT.md examples use
        # plain integers, so normalize integral values (25.0 -> 25).
        if fps is not None and float(fps).is_integer():
            fps = int(fps)
        entry = {
            'quality': f'{height}p',
            'height': height,
            'fps': fps,
            'ext': best.get('ext') or 'mp4',
            'filesize_mb': video_mb,
            'size_estimated': bool(video_mb and estimated),
            'selector': (
                f'bestvideo[height<={height}]+bestaudio/best[height<={height}]'
                if ffmpeg_available
                else f'best[height<={height}]/best'
            ),
            'mode': 'video',
        }
        # v2.2: warn the UI that merging needs FFmpeg - only for heights
        # above 720p on machines where it is not available. The server
        # auto-installs FFmpeg to make these qualities work.
        if not ffmpeg_available and height > 720:
            entry['needs_ffmpeg'] = True
        formats_out.append(entry)
    formats_out.sort(key=lambda entry: entry['height'], reverse=True)

    # Audio entries (v2: full set). The original-audio label includes its
    # container so the popup can show e.g. 'Original audio (m4a)'.
    # Conversion codecs are resolved server-side by _parse_audio_request().
    # v2.1 sizes: MP3 entries are estimated from the TARGET bitrate so
    # 320/192/128 differ; WAV from PCM rate; stream-copy formats (Opus/M4A/
    # Original) reuse the source audio stream size.
    best_audio_ext = (best_audio.get('ext') if best_audio else None) or 'm4a'

    def _audio_entry(label, ext, size_bytes):
        return {
            'quality': label,
            'ext': ext,
            'filesize_mb': _round_mb(size_bytes),
            'size_estimated': bool(size_bytes),
            'selector': 'bestaudio',
            'mode': 'audio',
        }

    audio_out = []
    if ffmpeg_available:
        for bitrate in (320, 192, 128):
            mp3_bytes = (
                float(duration) * bitrate * 125.0 if duration else audio_bytes)
            audio_out.append(_audio_entry(
                f'MP3 {bitrate}kbps', 'mp3', mp3_bytes))
        wav_bytes = (
            float(duration) * _WAV_BYTES_PER_SECOND if duration else None)
        audio_out.append(_audio_entry('WAV (lossless)', 'wav', wav_bytes))
        audio_out.append(_audio_entry('Opus', 'opus', audio_bytes))
        audio_out.append(_audio_entry('M4A (AAC)', 'm4a', audio_bytes))
    audio_out.append(_audio_entry(
        f'Original audio ({best_audio_ext})', best_audio_ext, audio_bytes))

    return formats_out, audio_out


# -----------------------------------------------------------------------------
# v2.5 - full language names for the subtitle picker.
# -----------------------------------------------------------------------------
# The extension's subtitle picker used to show raw codes ('aa (auto)');
# yt-dlp's info dict usually carries a human-readable track name
# (entries[i]['name']), but not always, so a built-in ISO-639 lookup table
# is used as the fallback. All names below are real ISO 639 registered
# English names (639-1 codes first, then the 639-2/3 codes YouTube
# auto-captions actually use, then a handful of legacy YouTube codes).
# Keys are lower case; lookups are case-insensitive (see
# _language_display_name). Codes NOT found here yield None and the UI
# falls back to the raw code, exactly like before v2.5.
_LANGUAGE_NAMES = {
    # --- ISO 639-1 (all 184 codes) ---------------------------------------
    'aa': 'Afar', 'ab': 'Abkhazian', 'ae': 'Avestan',
    'af': 'Afrikaans', 'ak': 'Akan', 'am': 'Amharic',
    'an': 'Aragonese', 'ar': 'Arabic', 'as': 'Assamese',
    'av': 'Avaric', 'ay': 'Aymara', 'az': 'Azerbaijani',
    'ba': 'Bashkir', 'be': 'Belarusian', 'bg': 'Bulgarian',
    'bh': 'Bihari', 'bi': 'Bislama', 'bm': 'Bambara',
    'bn': 'Bengali', 'bo': 'Tibetan', 'br': 'Breton',
    'bs': 'Bosnian', 'ca': 'Catalan', 'ce': 'Chechen',
    'ch': 'Chamorro', 'co': 'Corsican', 'cr': 'Cree',
    'cs': 'Czech', 'cu': 'Old Church Slavonic', 'cv': 'Chuvash',
    'cy': 'Welsh', 'da': 'Danish', 'de': 'German',
    'dv': 'Divehi', 'dz': 'Dzongkha', 'ee': 'Ewe',
    'el': 'Greek', 'en': 'English', 'eo': 'Esperanto',
    'es': 'Spanish', 'et': 'Estonian', 'eu': 'Basque',
    'fa': 'Persian', 'ff': 'Fulah', 'fi': 'Finnish',
    'fj': 'Fijian', 'fo': 'Faroese', 'fr': 'French',
    'fy': 'Western Frisian', 'ga': 'Irish', 'gd': 'Scottish Gaelic',
    'gl': 'Galician', 'gn': 'Guarani', 'gu': 'Gujarati',
    'gv': 'Manx', 'ha': 'Hausa', 'he': 'Hebrew',
    'hi': 'Hindi', 'ho': 'Hiri Motu', 'hr': 'Croatian',
    'ht': 'Haitian Creole', 'hu': 'Hungarian', 'hy': 'Armenian',
    'hz': 'Herero', 'ia': 'Interlingua', 'id': 'Indonesian',
    'ie': 'Interlingue', 'ig': 'Igbo', 'ii': 'Sichuan Yi',
    'ik': 'Inupiaq', 'io': 'Ido', 'is': 'Icelandic',
    'it': 'Italian', 'iu': 'Inuktitut', 'ja': 'Japanese',
    'jv': 'Javanese', 'ka': 'Georgian', 'kg': 'Kongo',
    'ki': 'Kikuyu', 'kj': 'Kuanyama', 'kk': 'Kazakh',
    'kl': 'Kalaallisut', 'km': 'Central Khmer', 'kn': 'Kannada',
    'ko': 'Korean', 'kr': 'Kanuri', 'ks': 'Kashmiri',
    'ku': 'Kurdish', 'kv': 'Komi', 'kw': 'Cornish',
    'ky': 'Kyrgyz', 'la': 'Latin', 'lb': 'Luxembourgish',
    'lg': 'Ganda', 'li': 'Limburgish', 'ln': 'Lingala',
    'lo': 'Lao', 'lt': 'Lithuanian', 'lu': 'Luba-Katanga',
    'lv': 'Latvian', 'mg': 'Malagasy', 'mh': 'Marshallese',
    'mi': 'Maori', 'mk': 'Macedonian', 'ml': 'Malayalam',
    'mn': 'Mongolian', 'mr': 'Marathi', 'ms': 'Malay',
    'mt': 'Maltese', 'my': 'Burmese', 'na': 'Nauru',
    'nb': 'Norwegian Bokmål', 'nd': 'North Ndebele', 'ne': 'Nepali',
    'ng': 'Ndonga', 'nl': 'Dutch', 'nn': 'Norwegian Nynorsk',
    'no': 'Norwegian', 'nr': 'South Ndebele', 'nv': 'Navajo',
    'ny': 'Chichewa', 'oc': 'Occitan', 'oj': 'Ojibwa',
    'om': 'Oromo', 'or': 'Oriya', 'os': 'Ossetian',
    'pa': 'Punjabi', 'pi': 'Pali', 'pl': 'Polish',
    'ps': 'Pashto', 'pt': 'Portuguese', 'qu': 'Quechua',
    'rm': 'Romansh', 'rn': 'Rundi', 'ro': 'Romanian',
    'ru': 'Russian', 'rw': 'Kinyarwanda', 'sa': 'Sanskrit',
    'sc': 'Sardinian', 'sd': 'Sindhi', 'se': 'Northern Sami',
    'sg': 'Sango', 'si': 'Sinhala', 'sk': 'Slovak',
    'sl': 'Slovenian', 'sm': 'Samoan', 'sn': 'Shona',
    'so': 'Somali', 'sq': 'Albanian', 'sr': 'Serbian',
    'ss': 'Swati', 'st': 'Southern Sotho', 'su': 'Sundanese',
    'sv': 'Swedish', 'sw': 'Swahili', 'ta': 'Tamil',
    'te': 'Telugu', 'tg': 'Tajik', 'th': 'Thai',
    'ti': 'Tigrinya', 'tk': 'Turkmen', 'tl': 'Tagalog',
    'tn': 'Tswana', 'to': 'Tonga', 'tr': 'Turkish',
    'ts': 'Tsonga', 'tt': 'Tatar', 'tw': 'Twi',
    'ty': 'Tahitian', 'ug': 'Uyghur', 'uk': 'Ukrainian',
    'ur': 'Urdu', 'uz': 'Uzbek', 've': 'Venda',
    'vi': 'Vietnamese', 'vo': 'Volapük', 'wa': 'Walloon',
    'wo': 'Wolof', 'xh': 'Xhosa', 'yi': 'Yiddish',
    'yo': 'Yoruba', 'za': 'Zhuang', 'zh': 'Chinese',
    'zu': 'Zulu',
    # --- ISO 639-2/3 codes YouTube auto-captions actually use -------------
    'ace': 'Acehnese', 'ach': 'Acholi', 'aii': 'Assyrian Neo-Aramaic',
    'alt': 'Southern Altai', 'arc': 'Aramaic', 'arn': 'Mapudungun',
    'ary': 'Moroccan Arabic', 'arz': 'Egyptian Arabic', 'ast': 'Asturian',
    'bal': 'Baluchi', 'ban': 'Balinese', 'bar': 'Bavarian',
    'bem': 'Bemba', 'ber': 'Berber', 'bjn': 'Banjar',
    'bho': 'Bhojpuri', 'brx': 'Bodo', 'bug': 'Buginese',
    'bua': 'Buriat', 'ceb': 'Cebuano', 'chm': 'Mari',
    'ckb': 'Central Kurdish', 'cmn': 'Mandarin Chinese',
    'crh': 'Crimean Tatar', 'csb': 'Kashubian',
    'dar': 'Dargwa', 'din': 'Dinka', 'doi': 'Dogri',
    'dsb': 'Lower Sorbian', 'fil': 'Filipino', 'fon': 'Fon',
    'fur': 'Friulian', 'gan': 'Gan Chinese', 'gag': 'Gagauz',
    'gom': 'Goan Konkani', 'gor': 'Gorontalo', 'gsw': 'Swiss German',
    'guz': 'Gusii', 'hak': 'Hakka', 'haw': 'Hawaiian',
    'hil': 'Hiligaynon', 'hne': 'Chhattisgarhi', 'hsb': 'Upper Sorbian',
    'iban': 'Iban', 'ilo': 'Iloko', 'inh': 'Ingush',
    'kaa': 'Karakalpak', 'kab': 'Kabyle', 'kam': 'Kamba',
    'kbd': 'Kabardian', 'kde': 'Makonde', 'kmr': 'Northern Kurdish',
    'kok': 'Konkani', 'krc': 'Karachay-Balkar', 'kri': 'Krio',
    'kum': 'Kumyk', 'lad': 'Ladino', 'lbe': 'Lak',
    'lez': 'Lezghian', 'lij': 'Ligurian', 'lld': 'Ladin',
    'lmo': 'Lombard', 'loz': 'Lozi', 'luo': 'Luo',
    'lzh': 'Classical Chinese', 'mad': 'Madurese', 'mag': 'Magahi',
    'mai': 'Maithili', 'mas': 'Masai', 'mdf': 'Moksha',
    'mhr': 'Eastern Mari', 'min': 'Minangkabau', 'mni': 'Manipuri',
    'mrj': 'Western Mari', 'myv': 'Erzya', 'nah': 'Nahuatl',
    'nan': 'Min Nan Chinese', 'nap': 'Neapolitan', 'nds': 'Low German',
    'new': 'Newari', 'nia': 'Nias', 'nog': 'Nogai',
    'nus': 'Nuer', 'nyn': 'Nyankole', 'pam': 'Kapampangan',
    'pap': 'Papiamento', 'pcm': 'Nigerian Pidgin', 'pms': 'Piedmontese',
    'pnb': 'Western Panjabi', 'quc': "K'iche'", 'raj': 'Rajasthani',
    'rup': 'Aromanian', 'sah': 'Yakut', 'sas': 'Sasak',
    'sat': 'Santali', 'scn': 'Sicilian', 'sco': 'Scots',
    'sh': 'Serbo-Croatian', 'shi': 'Tachelhit', 'shn': 'Shan',
    'srn': 'Sranan Tongo', 'srr': 'Serer', 'szl': 'Silesian',
    'tcy': 'Tulu', 'tum': 'Tumbuka', 'tzm': 'Central Atlas Tamazight',
    'tyv': 'Tuvinian', 'udm': 'Udmurt', 'umb': 'Umbundu',
    'vec': 'Venetian', 'war': 'Waray', 'wuu': 'Wu Chinese',
    'xal': 'Kalmyk', 'xmf': 'Mingrelian', 'yua': 'Yucatec Maya',
    'yue': 'Yue Chinese', 'zgh': 'Standard Moroccan Tamazight',
    'zza': 'Zaza',
    # --- legacy codes YouTube/yt-dlp still emit sometimes ------------------
    # YouTube served Hebrew as 'iw' and Indonesian as 'in' for years (the
    # pre-1989 ISO 639-1 codes); old histories/links still use them.
    'iw': 'Hebrew', 'in': 'Indonesian', 'ji': 'Yiddish',
}

# Small region/country table for two-part codes ('pt-BR' -> 'Portuguese
# (Brazil)'). Kept deliberately small: only the regions that actually
# appear often in YouTube caption codes. Unknown regions degrade to the
# base language name ('es-419' -> 'Spanish'), never to a guess.
_REGION_NAMES = {
    'br': 'Brazil', 'gb': 'United Kingdom', 'us': 'United States',
    'es': 'Spain', 'mx': 'Mexico', 'fr': 'France',
    'de': 'Germany', 'tw': 'Taiwan', 'cn': 'China',
    'hk': 'Hong Kong', 'in': 'India', 'jp': 'Japan',
    'kr': 'South Korea', 'ru': 'Russia', 'pt': 'Portugal',
    'it': 'Italy', 'nl': 'Netherlands', 'sa': 'Saudi Arabia',
    'eg': 'Egypt', 'tr': 'Turkey', 'pl': 'Poland',
    'vn': 'Vietnam', 'th': 'Thailand', 'id': 'Indonesia',
}


def _language_display_name(lang, entries_name=None):
    """Full English language name for a subtitle track code (or None).

    Resolution order (first hit wins):
      1. the track's own name from the yt-dlp info dict (entries_name) when
         it is a non-empty string - YouTube's own spelling is the best one;
      2. the exact code in _LANGUAGE_NAMES (case-insensitive: 'BN' -> 'bn');
      3. variant/base-code lookup: a trailing '-orig' is stripped
         ('bn-orig' -> 'Bengali'), and for two-part codes the region part
         is resolved through _REGION_NAMES ('pt-BR' -> 'Portuguese
         (Brazil)') or, when the region is unknown, the base language name
         is returned ('es-419' -> 'Spanish');
      4. None - the UI then falls back to showing the raw code, exactly
         like it did before v2.5.
    """
    if isinstance(entries_name, str) and entries_name.strip():
        return entries_name.strip()
    code = (lang or '').strip()
    if not code:
        return None
    # Strip the '-orig' suffix: YouTube marks "original language" tracks
    # with it, and the base code carries the real language name.
    if code.lower().endswith('-orig'):
        code = code[:-len('-orig')]
    lower = code.lower()
    if not lower:
        return None
    name = _LANGUAGE_NAMES.get(lower)
    if name:
        return name
    # Two-part (or longer) codes such as 'pt-BR', 'zh-Hans' or
    # 'sr-Latn': resolve the region through the small common-region table
    # when possible, otherwise degrade to the base language name.
    parts = lower.split('-')
    if len(parts) >= 2:
        base_name = _LANGUAGE_NAMES.get(parts[0])
        if len(parts) == 2:
            region_name = _REGION_NAMES.get(parts[1])
            if base_name and region_name:
                return f'{base_name} ({region_name})'
        return base_name
    return None


def _extract_subtitle_list(info, max_items=150):
    """Collect available subtitle tracks from a yt-dlp info dict.

    v2.5: returns [{'lang': 'en', 'name': 'English', 'auto': False}, ...]:
    manual (human-made) tracks first (sorted by lang code), then
    auto-generated ones, deduplicated by lang and capped at max_items
    (150 - videos with 100+ auto-caption languages keep the payload small
    while the picker can now show far more than the old 60 entries).
    'name' is the full English language name, taken from the FIRST track
    entry dict that carries a non-empty string 'name' (yt-dlp provides it
    for most tracks, e.g. info['subtitles']['en'][0]['name'] == 'English')
    or from the built-in _LANGUAGE_NAMES table; None when unknown (the UI
    then falls back to the raw code, so the field is purely additive and
    backwards compatible).
    """
    tracks = []
    seen = set()
    manual = info.get('subtitles') or {}
    auto = info.get('automatic_captions') or {}

    def _add_track(lang, entries, is_auto):
        if lang in seen:
            return
        if not (isinstance(entries, list) and entries):
            return
        seen.add(lang)
        # yt-dlp gives each track a list of format dicts (vtt/srv/ttml...);
        # the human-readable language name sits on the entry dict itself.
        entries_name = None
        for entry in entries:
            if isinstance(entry, dict):
                candidate = entry.get('name')
                if isinstance(candidate, str) and candidate.strip():
                    entries_name = candidate
                    break
        tracks.append({
            'lang': lang,
            'name': _language_display_name(lang, entries_name),
            'auto': is_auto,
        })

    for lang in sorted(manual.keys()):
        _add_track(lang, manual.get(lang), False)
    for lang in sorted(auto.keys()):
        _add_track(lang, auto.get(lang), True)
    return tracks[:max_items]


# =============================================================================
# SECTION 12 - REST endpoints
# =============================================================================
@app.route('/', methods=['GET'])
def index():
    """Browser sanity check: plain JSON confirming the server is alive."""
    try:
        return jsonify({
            'ok': True,
            'name': 'YouTube Quality Downloader companion',
            'version': SERVER_VERSION,
        })
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


# -----------------------------------------------------------------------------
# v2.1: in-process /formats response cache (video_id -> payload). This makes
# re-opening the same video instant even when the background service worker
# was restarted and lost its own cache. TTL 10 minutes, bounded size.
# -----------------------------------------------------------------------------
_INFO_CACHE = {}
_INFO_CACHE_TTL = 600.0
_INFO_CACHE_MAX = 40
_INFO_CACHE_LOCK = threading.Lock()


def _info_cache_get(video_id):
    """Return a cached /formats payload for this video, or None (expired)."""
    if not video_id:
        return None
    with _INFO_CACHE_LOCK:
        entry = _INFO_CACHE.get(video_id)
        if not entry:
            return None
        if time.time() - entry['ts'] > _INFO_CACHE_TTL:
            _INFO_CACHE.pop(video_id, None)
            return None
        return entry['payload']


def _info_cache_put(video_id, payload):
    """Cache a successful /formats payload (bounded, newest wins)."""
    if not video_id:
        return
    with _INFO_CACHE_LOCK:
        if len(_INFO_CACHE) >= _INFO_CACHE_MAX:
            # Drop the oldest third; simple and cheap.
            oldest = sorted(_INFO_CACHE.items(), key=lambda kv: kv[1]['ts'])
            for key, _entry in oldest[:max(1, len(oldest) // 3)]:
                _INFO_CACHE.pop(key, None)
        _INFO_CACHE[video_id] = {'payload': payload, 'ts': time.time()}


def _info_cache_clear():
    """Test/ops helper: drop every cached payload."""
    with _INFO_CACHE_LOCK:
        _INFO_CACHE.clear()


@app.route('/settings', methods=['GET'])
def get_settings():
    """GET /settings -> current companion-server settings (download folder)."""
    try:
        try:
            ytdlp_version = yt_dlp.version.__version__
        except Exception:  # noqa: BLE001 - best effort
            ytdlp_version = 'unknown'
        return jsonify({
            'ok': True,
            'download_dir': str(DOWNLOADS_DIR),
            'download_dir_custom': bool(_SETTINGS['download_dir']),
            'version': SERVER_VERSION,
            'yt_dlp': ytdlp_version,
            'ffmpeg': ffmpeg_available(),
            # v2.2: let the UI show the FFmpeg auto-install state.
            'ffmpeg_status': FFMPEG_STATE['status'],
            'ffmpeg_progress': FFMPEG_STATE['progress'],
        })
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/settings', methods=['POST'])
def update_settings():
    """POST {"download_dir": "..."} -> change the download folder.

    Absolute paths are recommended (Windows example: 'D:\\YouTube Downloads').
    A relative path is resolved against the server folder. An empty string
    resets to the automatic default (~/Downloads). The folder is created when
    missing; a failure returns {ok:false, error:...} with a friendly message.
    """
    try:
        payload = request.get_json(silent=True) or {}
        raw = payload.get('download_dir')
        if raw is None or not isinstance(raw, str):
            return jsonify({'ok': False,
                            'error': 'Please provide "download_dir" as a '
                                     'folder path (empty string resets to '
                                     'the default).'})
        try:
            path = set_download_dir(raw)
        except ValueError as exc:
            return jsonify({'ok': False, 'error': str(exc)})
        return jsonify({
            'ok': True,
            'download_dir': str(path),
            'download_dir_custom': bool(_SETTINGS['download_dir']),
        })
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/health', methods=['GET'])
def health():
    """Liveness probe used by the extension's PING_SERVER message."""
    try:
        try:
            ytdlp_version = yt_dlp.version.__version__
        except Exception:  # noqa: BLE001 - version introspection is best-effort
            ytdlp_version = 'unknown'
        _kick_update_check()
        latest = _PYPI_STATE['latest']  # cached value; may be None early on
        return jsonify({
            'ok': True,
            'version': SERVER_VERSION,
            'yt_dlp': ytdlp_version,
            'ffmpeg': ffmpeg_available(),
            # v2.2: FFmpeg auto-install state (e.g. 'fetching' + percent).
            'ffmpeg_status': FFMPEG_STATE['status'],
            'ffmpeg_progress': FFMPEG_STATE['progress'],
            'js_runtime': _detect_js_runtime(),
            'downloads_dir': str(DOWNLOADS_DIR),
            # --- v2 fields -------------------------------------------------
            'ytdlp_latest': latest,
            'ytdlp_outdated': bool(
                latest and ytdlp_version != 'unknown'
                and _is_version_newer(ytdlp_version, latest)
            ),
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({'ok': False, 'error': str(exc)})


def _formats_playlist(url):
    """Handle a playlist /formats request: list entries via extract_flat.

    extract_flat avoids fetching full info (and formats) for every video in
    the list - even a 200-video playlist answers with one web request.
    A watch URL that also carries &list=... is rewritten to the pure
    playlist URL first (yt-dlp would otherwise extract the single video).
    """
    try:
        # watch?v=ID&list=PL... -> youtube.com/playlist?list=PL...
        list_match = re.search(r'[?&]list=([A-Za-z0-9_-]+)', url or '')
        if list_match and 'watch?' in (url or ''):
            url = 'https://www.youtube.com/playlist?list=' + list_match.group(1)
        pl_opts = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'extract_flat': 'in_playlist',
            'socket_timeout': 30,
            'logger': _QuietLogger(),
        }
        _apply_cookies(pl_opts)
        with yt_dlp.YoutubeDL(pl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            return jsonify({'ok': False, 'error': _NETWORK_FRIENDLY})
        entries_raw = info.get('entries')
        if info.get('_type') != 'playlist' or not entries_raw:
            return jsonify({'ok': False,
                            'error': 'No playlist found at that URL - is it '
                                     'a single video? Open it normally and '
                                     'pick a quality instead.'})
        entries = []
        for item in entries_raw:
            if not isinstance(item, dict):
                continue
            entry_id = item.get('id')
            entry_url = (item.get('url') or item.get('webpage_url')
                         or (f'https://www.youtube.com/watch?v={entry_id}'
                             if entry_id else None))
            entries.append({
                'video_id': entry_id,
                'title': item.get('title') or entry_id,
                'url': entry_url,
                'duration': item.get('duration'),
                'thumbnail': item.get('thumbnail'),
            })
        total = len(entries)
        truncated = total > MAX_PLAYLIST_ENTRIES
        log.info('Playlist fetched: %d entr(ies)%s for %s', total,
                 ' (truncated)' if truncated else '', url)
        return jsonify({
            'ok': True,
            'playlist': True,
            'title': info.get('title') or 'Playlist',
            'count': total,
            'truncated': truncated,
            'entries': entries[:MAX_PLAYLIST_ENTRIES],
        })
    except YTDLP_ERRORS as exc:
        error_message = _final_error_message(exc)
        log.info('Playlist request failed for %s: %s', url, error_message)
        return jsonify({'ok': False, 'error': error_message})
    except Exception as exc:  # noqa: BLE001
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/formats', methods=['POST'])
def formats():
    """POST {"url"} -> metadata + quality list for one YouTube video.

    POST {"url", "playlist": true} -> list of the playlist's videos instead
    (v2), so the extension can queue a whole playlist as batch downloads.
    Heavy lifting is delegated to yt-dlp's extract_info(download=False).
    Network/yt-dlp failures are converted to the friendly contract error.
    """
    try:
        payload = request.get_json(silent=True) or {}
        url = _clean_str(payload.get('url'))

        # Contract validation: accept ANY YouTube URL we can pull an
        # 11-char video id from - watch pages, Shorts (/shorts/<id>),
        # live VODs (/live/<id>), embeds and youtu.be short links - OR a
        # playlist URL (v2: youtube.com/playlist?list=... or watch?...&list=).
        video_id = _video_id_from_url(url)
        looks_like_playlist = bool(
            re.search(r'[?&]list=', url or '') or '/playlist' in (url or ''))
        if not url or (not video_id and not looks_like_playlist):
            return jsonify({'ok': False,
                            'error': 'Please provide a YouTube video URL '
                                     '(watch, Shorts, playlist or youtu.be '
                                     'link).'})

        # v2: explicit playlist request (or a bare playlist URL) lists the
        # playlist's videos instead of one video's qualities.
        if payload.get('playlist') or (looks_like_playlist and not video_id):
            return _formats_playlist(url)

        # v2.1: serve a cached payload for a video we answered recently.
        cached = _info_cache_get(video_id)
        if cached is not None:
            log.debug('Formats served from in-process cache for %s', video_id)
            return jsonify(cached)

        info_opts = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'noplaylist': True,
            # v2.1: 15 s instead of 30 - a dead connection fails fast and the
            # player-client chain (or the friendly error) takes over sooner.
            'socket_timeout': 15,
            # Fail fast: yt-dlp's default retries a failing webpage 3 times,
            # which makes a rejected video take many seconds to report back.
            # One retry is enough - the real resilience comes from the
            # player-client fallback chain below, not from re-hitting the
            # same client. (Downloads keep the robust defaults.)
            'extractor_retries': 1,
            'socket_retries': 1,
            'logger': _QuietLogger(),
        }
        # Use the JS runtime found on this machine (node/bun/...): newer
        # yt-dlp only enables Deno by default and warns formats may be
        # missing otherwise. Safe no-op on older yt-dlp versions.
        info_opts.update(_js_runtime_opts())
        _apply_cookies(info_opts)
        try:
            # Player-client fallback: retry with different clients when the
            # defaults are refused ('This video is not available').
            info, used_args = _extract_with_fallback(url, info_opts, video_id)
            _remember_client_hint(info.get('id'), used_args)
        except YTDLP_ERRORS as exc:
            error_message = _final_error_message(exc)
            log.info('Formats request failed for %s: %s', url, error_message)
            return jsonify({'ok': False, 'error': error_message})
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'error': str(exc)})

        # Defensive: playlists / non-dict results -> use the first entry.
        if not isinstance(info, dict):
            return jsonify({'ok': False, 'error': _NETWORK_FRIENDLY})
        if info.get('_type') == 'playlist' or info.get('entries'):
            entries = [e for e in (info.get('entries') or []) if isinstance(e, dict)]
            if not entries:
                return jsonify({'ok': False, 'error': 'No videos found at that URL.'})
            info = entries[0]

        has_ffmpeg = ffmpeg_available()
        formats_list, audio_list = _build_formats(info, has_ffmpeg)

        log.info('Formats fetched for %s -> %d heights, ffmpeg=%s',
                 info.get('id'), len(formats_list), has_ffmpeg)
        payload = {
            'ok': True,
            'video_id': info.get('id'),
            'title': info.get('title'),
            'channel': info.get('uploader') or info.get('channel'),
            'duration': info.get('duration'),      # may be None (live streams)
            'thumbnail': info.get('thumbnail'),
            'ffmpeg': has_ffmpeg,
            # v2.2: where files are saved + FFmpeg auto-install state.
            'download_dir': str(DOWNLOADS_DIR),
            'ffmpeg_fetching': FFMPEG_STATE['status'] == 'fetching',
            'ffmpeg_progress': FFMPEG_STATE['progress'],
            'subtitles': _extract_subtitle_list(info),
            'formats': formats_list,
            'audio': audio_list,
        }
        _info_cache_put(info.get('id'), payload)
        return jsonify(payload)
    except Exception as exc:  # noqa: BLE001 - contract error convention
        log.exception('POST /formats failed')
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/download', methods=['POST'])
def download():
    """POST {"url"} or {"urls": [...]} + selector/mode/quality/title/subtitle.

    v2: accepts a single URL (backwards compatible) or a batch of URLs (from
    playlist downloads and the popup's multi-URL box; all jobs share the same
    mode/quality/selector). Jobs are pushed onto the worker pool - up to
    MAX_CONCURRENT_DOWNLOADS run in parallel, the rest show a queue position.
    """
    try:
        payload = request.get_json(silent=True) or {}
        selector = _clean_str(payload.get('selector'))
        mode = _clean_str(payload.get('mode'))
        quality = _clean_str(payload.get('quality'))
        title = _clean_str(payload.get('title'))
        subtitle = _clean_str(payload.get('subtitle')) or None

        raw_urls = payload.get('urls')
        if isinstance(raw_urls, list):
            urls = [_clean_str(u) for u in raw_urls if _clean_str(u)]
        else:
            url = _clean_str(payload.get('url'))
            urls = [url] if url else []

        if not urls:
            return jsonify({'ok': False,
                            'error': 'Please provide a YouTube video URL.'})
        if len(urls) > MAX_BATCH_URLS:
            return jsonify({'ok': False,
                            'error': f'A batch may contain at most '
                                     f'{MAX_BATCH_URLS} URLs.'})
        if not selector:
            return jsonify({'ok': False,
                            'error': 'Please provide a format selector.'})
        if mode not in ('video', 'audio'):
            return jsonify({'ok': False,
                            "error": "Mode must be 'video' or 'audio'."})
        if mode == 'audio':
            subtitle = None  # subtitles apply to video downloads only

        has_ffmpeg = ffmpeg_available()
        selector = _sanitize_selector(selector, mode, has_ffmpeg)

        _ensure_workers()
        job_ids = []
        for entry_url in urls:
            job_id = uuid.uuid4().hex[:12]  # 12-char id, as in CONTRACT.md
            with JOBS_LOCK:
                JOBS[job_id] = _create_job(
                    job_id, entry_url, selector, mode, quality, title,
                    _video_id_from_url(entry_url), subtitle=subtitle,
                )
                _prune_jobs_locked()
                _recompute_queue_positions_locked()
            JOB_QUEUE.put(job_id)
            job_ids.append(job_id)
            log.info('Job %s queued: mode=%s quality=%s subtitle=%s title=%r',
                     job_id, mode, quality, subtitle, title)

        response = {'ok': True, 'job_ids': job_ids, 'count': len(job_ids)}
        # Backwards compatibility for single-URL callers (v1 contract).
        response['job_id'] = job_ids[0]
        return jsonify(response)
    except Exception as exc:  # noqa: BLE001 - contract error convention
        log.exception('POST /download failed')
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/cancel', methods=['POST'])
def cancel_job():
    """POST {"job_id"} -> {"ok": true, "state": ...} (404 for unknown ids).

    queued    -> marked 'cancelled' immediately; the worker skips it later
    running   -> the progress hook raises on its next tick, yt-dlp aborts,
                 and the job is marked 'cancelled'
    otherwise -> no-op; the current terminal state is returned
    """
    try:
        payload = request.get_json(silent=True) or {}
        job_id = _clean_str(payload.get('job_id'))
        if not job_id:
            return jsonify({'ok': False, 'error': 'Please provide job_id.'})
        cancelled_now = False
        item = None
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is None:
                return jsonify({'ok': False, 'error': 'Unknown job'}), 404
            state = job.get('state')
            if state in ('finished', 'error', 'cancelled'):
                return jsonify({'ok': True, 'state': state})
            job['_cancel'] = True
            if state == 'queued':
                job['state'] = 'cancelled'
                job['error'] = 'Cancelled before download started.'
                job['finished_at'] = time.time()
                job['queue_position'] = None
                item = _history_item_from_job(job)
                _prune_jobs_locked()
                _recompute_queue_positions_locked()
                cancelled_now = True
            else:
                log.info('Job %s: cancellation requested - stopping at the '
                         'next progress tick.', job_id)
        if cancelled_now and item:
            _append_history(item)
        return jsonify({'ok': True,
                        'state': 'cancelled' if cancelled_now else 'downloading'})
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/jobs', methods=['GET'])
def jobs_listing():
    """GET /jobs -> the queue view: active jobs first (oldest first), then
    the 20 most recently finished/errored/cancelled jobs."""
    try:
        with JOBS_LOCK:
            snapshots = [_public_job(job) for job in JOBS.values()]
        active_states = ('queued', 'downloading', 'processing')
        active = [j for j in snapshots if j.get('state') in active_states]
        recent = [j for j in snapshots if j.get('state') not in active_states]
        active.sort(key=lambda j: j.get('created_at') or 0.0)
        recent.sort(
            key=lambda j: j.get('finished_at') or j.get('created_at') or 0.0,
            reverse=True,
        )
        return jsonify({'ok': True, 'jobs': active + recent[:20]})
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


# -----------------------------------------------------------------------------
# v2.3: clear the queue view - drop every non-active job from the registry.
# Active jobs (queued/downloading/processing) are never touched.
# -----------------------------------------------------------------------------
@app.route('/jobs/clear', methods=['POST'])
def jobs_clear():
    """POST /jobs/clear -> {"ok": true, "cleared": <count>}.

    Removes all NON-ACTIVE jobs (state finished/error/cancelled) from the
    in-memory JOBS registry so cancelled/finished rows stop cluttering the
    queue UI. On failure: {"ok": false, "error": ...} (HTTP 200, per the
    error convention).
    """
    try:
        cleared = 0
        with JOBS_LOCK:
            stale = [
                stale_id for stale_id, job in JOBS.items()
                if job.get('state') in ('finished', 'error', 'cancelled')
            ]
            for stale_id in stale:
                JOBS.pop(stale_id, None)
                cleared += 1
            _recompute_queue_positions_locked()
        if cleared:
            log.info('Cleared %d finished/errored/cancelled job(s) from the '
                     'queue view.', cleared)
        return jsonify({'ok': True, 'cleared': cleared})
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/status/<job_id>', methods=['GET'])
def status(job_id):
    """GET /status/{job_id} -> live job state, or HTTP 404 for unknown ids."""
    try:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            snapshot = _public_job(job) if job is not None else None
        if snapshot is None:
            # The ONLY endpoint allowed to answer non-200 per CONTRACT.md.
            return jsonify({'ok': False, 'error': 'Unknown job'}), 404
        return jsonify(snapshot)
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/history', methods=['GET'])
def history():
    """GET /history -> persisted finished/errored downloads, newest first.

    Downloads still in flight are merged in front of the persisted list so
    the popup can show live entries too (the state field carries the live
    state, e.g. 'downloading').
    """
    try:
        with _HISTORY_LOCK:
            persisted = [dict(item) for item in _load_history()]
        # v2.3: keep the payload shape uniform for rows persisted before the
        # subtitle_file field existed.
        for item in persisted:
            item.setdefault('subtitle_file', None)
        persisted_ids = {item.get('job_id') for item in persisted}

        live_items = []
        with JOBS_LOCK:
            for job in JOBS.values():
                if job.get('state') in ('queued', 'downloading', 'processing'):
                    live_items.append(_history_item_from_job(job))
        # Newest-first ordering: live jobs are by definition the newest.
        live_items = [i for i in live_items if i.get('job_id') not in persisted_ids]

        return jsonify({'ok': True, 'items': live_items + persisted})
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


@app.route('/open-folder', methods=['POST'])
def open_folder():
    """POST /open-folder -> open DOWNLOADS_DIR in the OS file manager."""
    try:
        if sys.platform == 'win32':
            # os.startfile exists only on Windows; opens Explorer directly.
            os.startfile(str(DOWNLOADS_DIR))  # noqa: S606
        elif sys.platform == 'darwin':
            subprocess.run(['open', str(DOWNLOADS_DIR)], check=False)
        else:
            subprocess.run(['xdg-open', str(DOWNLOADS_DIR)], check=False)
        return jsonify({'ok': True})
    except FileNotFoundError:
        # Linux box without xdg-open (e.g. a headless server) - keep it friendly.
        return jsonify({'ok': False,
                        'error': 'Could not open the downloads folder - no file '
                                 'manager available on this system.'})
    except Exception as exc:  # noqa: BLE001 - contract error convention
        return jsonify({'ok': False, 'error': str(exc)})


# =============================================================================
# SECTION 13 - Startup
# =============================================================================
# v2.4: single-instance guard. The watchdog (server/companion_watchdog.py,
# registered with the OS autostart by install.py) keeps exactly one server
# instance alive; any second instance must exit instead of fighting over
# port 8765.
def _server_already_running():
    """v2.4: True when another companion server instance already serves.

    Probes http://127.0.0.1:8765/health with a 2 s timeout. Only a JSON
    payload with ok==True counts, so an unrelated app squatting on the port
    is NOT mistaken for us (binding would then fail loudly, which is the
    right outcome). Any error - nothing listening, timeout, bad JSON -
    means "not running". Never raises.
    """
    try:
        with urllib.request.urlopen('http://%s:%d/health' % (HOST, PORT),
                                    timeout=2) as resp:
            data = json.loads(resp.read().decode('utf-8', 'replace'))
        return isinstance(data, dict) and data.get('ok') is True
    except Exception:  # noqa: BLE001 - nothing listening / probe failed
        return False


def main():
    """Print a friendly banner, quiet Werkzeug request logs, then serve."""
    ffmpeg_found = ffmpeg_available()
    if FFMPEG_STATE['status'] == 'fetching':
        # v2.2: a static build is being downloaded in the background.
        ffmpeg_line = ('auto-installing FFmpeg (...) - MP3 extraction and '
                       'merged MP4 downloads will be enabled when it '
                       'finishes')
    elif ffmpeg_found:
        ffmpeg_line = 'found - MP3 extraction and merged MP4 downloads enabled'
    else:
        ffmpeg_line = 'NOT found - MP3 extraction and merged MP4 downloads disabled'
    js_runtime = _detect_js_runtime()
    js_line = ('found (' + js_runtime + ') - best format availability'
               if js_runtime else
               'NOT found - some qualities may be missing. Install Deno '
               '(https://deno.com) for best results')
    try:
        ytdlp_current = yt_dlp.version.__version__
    except Exception:  # noqa: BLE001
        ytdlp_current = 'unknown'
    latest_ytdlp = _latest_ytdlp_version()
    if latest_ytdlp and _is_version_newer(ytdlp_current, latest_ytdlp):
        update_line = (f'OUTDATED - you have {ytdlp_current}, latest is '
                       f'{latest_ytdlp}. Run update_ytdlp.bat / update_ytdlp.sh')
    elif latest_ytdlp:
        update_line = f'up to date ({ytdlp_current})'
    else:
        update_line = f'could not check (you have {ytdlp_current})'

    banner = (
        '\n'
        '============================================================\n'
        '  YouTube Quality Downloader  -  companion server v'
        + SERVER_VERSION + '\n'
        '============================================================\n'
        f'  Server URL    : http://{HOST}:{PORT}\n'
        f'  Downloads dir : {DOWNLOADS_DIR}\n'
        f'                  (change it any time on the extension\'s '
        f'options page or POST /settings)\n'
        f'  ffmpeg        : {ffmpeg_line}\n'
        f'  JS runtime    : {js_line}\n'
        f'  yt-dlp update : {update_line}\n'
        f'  Parallel      : {MAX_CONCURRENT_DOWNLOADS} downloads at once\n'
        '============================================================\n'
        '  Keep this window/script running while using the extension.\n'
        '============================================================'
    )
    print(banner)
    log.info('Companion server listening on http://%s:%d', HOST, PORT)
    log.info('Downloads directory: %s', DOWNLOADS_DIR)
    log.info('ffmpeg: %s', 'available' if ffmpeg_found else 'not found')
    log.info('JS runtime: %s', js_runtime or 'not found')
    log.info('yt-dlp update: %s', update_line)

    # Werkzeug logs every request at INFO; that noise would drown our own
    # messages, so keep only warnings and errors from it.
    logging.getLogger('werkzeug').setLevel(logging.WARNING)

    # v2.4: single-instance guard. A second instance (manual double-start of
    # start_server.bat, or a watchdog race) exits right here; the instance
    # that is already serving simply keeps serving.
    if _server_already_running():
        log.info('Companion server is already running on port %d - this '
                 'window can be closed; the running instance keeps '
                 'serving.', PORT)
        sys.exit(0)

    # threaded=True: progress polling from the extension must never be blocked
    # by a /formats call. debug/use_reloader off: this is a local production
    # helper, and the reloader would spawn a second process.
    app.run(host=HOST, port=PORT, threaded=True, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
