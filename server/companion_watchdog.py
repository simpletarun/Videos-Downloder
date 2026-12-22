#!/usr/bin/env python3
"""
YouTube Quality Downloader - companion server watchdog (v2.4).

Why this file exists: non-technical users had to open start_server.bat and
keep the window alive. Since v2.4 that is no longer needed:

    install.py registers THIS script with the OS autostart
    (Windows: Startup shortcut / Run key; macOS/Linux: autostart .desktop).
    The OS then starts the watchdog at login, and the watchdog keeps
    server/server.py (the local companion server on port 8765) alive:

        OS autostart  ->  companion_watchdog.py  ->  server.py (as needed)

Flow, once per cycle:
    1. GET http://127.0.0.1:8765/health (short timeout).
    2. Healthy (ok==True AND our payload shape)? -> do nothing, sleep.
    3. Not healthy -> start server.py as a detached background process,
       wait until it answers /health, log the outcome once.

The watchdog is the healer, so it must never die: every cycle is wrapped
in try/except and every log write is failure-proof too. It is
dependency-free (stdlib only) and argparse-free - it takes no flags,
it is simply started and kept running.

Note: if server.py dies mid-download, the watchdog restarts it right away;
in-flight download jobs live in the server's memory, so they are lost -
finished downloads on disk are of course unaffected.

Run from the project root for a manual smoke test:
    python server/companion_watchdog.py        (Ctrl+C to stop)
"""

import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# =============================================================================
# SECTION 1 - Constants
# =============================================================================
# Project root = parent of the server/ directory this file lives in.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = PROJECT_ROOT / 'server' / 'server.py'
LOG_FILE = PROJECT_ROOT / 'server' / 'watchdog.log'

# Where the companion server's liveness probe lives (extension + server use
# the same port, see CONTRACT.md).
HEALTH_URL = 'http://127.0.0.1:8765/health'

# Timing: check every 10 s; give a freshly started server 20 s to come up.
CHECK_INTERVAL_S = 10
HEALTH_TIMEOUT_S = 3
START_TIMEOUT_S = 20

# watchdog.log is capped so it can never grow without bound: when it exceeds
# 200 KB it is truncated to its last 50 KB before the next line is appended.
WATCHDOG_LOG_MAX_BYTES = 200 * 1024
WATCHDOG_LOG_KEEP_BYTES = 50 * 1024

# Windows-only Popen flag: the server child must not pop up a console window.
CREATE_NO_WINDOW = 0x08000000


# =============================================================================
# SECTION 2 - Logging (append-only, timestamped, capped, never fatal)
# =============================================================================
def _truncate_log_if_too_big():
    """Cap watchdog.log: > 200 KB -> keep only the newest ~50 KB."""
    try:
        size = LOG_FILE.stat().st_size
    except OSError:
        return  # file does not exist (yet) - nothing to cap
    if size <= WATCHDOG_LOG_MAX_BYTES:
        return
    try:
        with open(LOG_FILE, 'rb') as fh:
            fh.seek(max(0, size - WATCHDOG_LOG_KEEP_BYTES))
            tail = fh.read()
        # Drop the first, almost certainly mid-line-cut, fragment.
        newline = tail.find(b'\n')
        if 0 <= newline < len(tail) - 1:
            tail = tail[newline + 1:]
        tmp = LOG_FILE.with_name(LOG_FILE.name + '.tmp')
        with open(tmp, 'wb') as fh:
            fh.write(b'--- watchdog log truncated (kept the last 50 KB) ---\n')
            fh.write(tail)
        os.replace(tmp, LOG_FILE)
    except Exception:  # noqa: BLE001 - a failing cap must never break logging
        pass


def log(message):
    """Append one ISO-timestamped line to watchdog.log; never raises."""
    line = '%s %s\n' % (
        datetime.datetime.now().isoformat(timespec='seconds'), message)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _truncate_log_if_too_big()
        with open(LOG_FILE, 'a', encoding='utf-8', errors='replace') as fh:
            fh.write(line)
    except Exception:  # noqa: BLE001 - logging may never crash the healer
        pass


# =============================================================================
# SECTION 3 - Python interpreter resolution (bundled runtime -> venv -> us)
# =============================================================================
# v2.5 contract: every candidate interpreter is VERIFIED by actually running
# it before it is trusted. A moved project folder can leave a stale .venv
# behind (broken pip launchers, "Fatal error in launcher"), and Windows users
# without any system Python rely on the bundled runtime that install.py
# extracts to runtime\python\. Candidate order:
#     Windows: runtime\python\pythonw.exe   (bundled private runtime)
#              .venv\Scripts\pythonw.exe    (project venv, no console window)
#              .venv\Scripts\python.exe     (project venv)
#     other:   .venv/bin/python
# Last resort: the interpreter running this watchdog (sys.executable), with a
# clear one-time warning - without the runtime or venv, yt-dlp/flask may be
# missing and downloads will not work.
_PYTHON_CACHE = {'path': None, 'warned': False}


def _python_runs(candidate):
    """True only if candidate really is a working Python interpreter.

    Runs '<candidate> -c "import sys"' with a hard 15 s timeout and checks
    the exit code, so broken files, stale venvs and permission problems are
    caught here instead of breaking every start attempt later. Never raises.
    """
    kwargs = {}
    if sys.platform == 'win32':
        kwargs['creationflags'] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run([str(candidate), '-c', 'import sys'],
                              capture_output=True, timeout=15, **kwargs)
        return proc.returncode == 0
    except Exception:  # noqa: BLE001 - missing file/timeout/OSError -> unusable
        return False


def resolve_python():
    r"""Return the interpreter used to run the server child process.

    Preference order (each candidate must exist AND pass the live probe in
    _python_runs before it is trusted, so a stale or broken venv/runtime is
    skipped instead of being used):
      1. Windows only: runtime\python\pythonw.exe - the bundled private
         Python shipped with the package (extracted by install.py), so
         Windows users need no system Python at all; pythonw.exe keeps a
         console window from appearing.
      2. Windows only: .venv\Scripts\pythonw.exe, then
         .venv\Scripts\python.exe - the project venv install.py creates.
      3. Non-Windows: .venv/bin/python.
      4. Last resort: the interpreter running this watchdog
         (sys.executable). A clear warning is logged once, because without
         the runtime or venv the yt-dlp/flask dependencies may be absent.

    The result is cached in _PYTHON_CACHE, so probing happens at most once
    per watchdog process.
    """
    if _PYTHON_CACHE['path']:
        return _PYTHON_CACHE['path']
    if sys.platform == 'win32':
        candidates = [
            PROJECT_ROOT / 'runtime' / 'python' / 'pythonw.exe',
            PROJECT_ROOT / '.venv' / 'Scripts' / 'pythonw.exe',
            PROJECT_ROOT / '.venv' / 'Scripts' / 'python.exe',
        ]
    else:
        candidates = [PROJECT_ROOT / '.venv' / 'bin' / 'python']
    for candidate in candidates:
        if candidate.exists() and _python_runs(candidate):
            _PYTHON_CACHE['path'] = candidate
            return _PYTHON_CACHE['path']
    if not _PYTHON_CACHE['warned']:
        _PYTHON_CACHE['warned'] = True
        log('no working runtime/venv python found (run install.py first) '
            '- falling back to the current interpreter, so yt-dlp/flask '
            'may be missing (warned once)')
    _PYTHON_CACHE['path'] = Path(sys.executable)
    return _PYTHON_CACHE['path']


# =============================================================================
# SECTION 4 - Health check (with identity guard)
# =============================================================================
def check_health():
    """True only when OUR companion server answers /health.

    The payload must be JSON with ok==True AND carry a 'name'/'version'
    field - that way some unrelated app squatting on port 8765 is not
    mistaken for our server. Any error (nothing listening, timeout, bad
    JSON, ...) returns False. Never raises.
    """
    try:
        with urllib.request.urlopen(HEALTH_URL,
                                    timeout=HEALTH_TIMEOUT_S) as resp:
            raw = resp.read()
        data = json.loads(raw.decode('utf-8', 'replace'))
    except Exception:  # noqa: BLE001 - offline/probe failures are normal
        return False
    if not isinstance(data, dict) or data.get('ok') is not True:
        return False
    # Identity guard: our server always reports its version (see /health in
    # server.py); a random other service usually does not.
    return ('name' in data) or ('version' in data)


def is_server_healthy():
    """Thin public wrapper around check_health() for tests and scripts."""
    return check_health()


# =============================================================================
# SECTION 5 - Starting the companion server
# =============================================================================
def start_server():
    """Start server/server.py as a detached child. Returns Popen or None."""
    python = resolve_python()
    if not SERVER_SCRIPT.exists():
        log('server script not found: %s - the install looks broken; '
            'run install.py again' % SERVER_SCRIPT)
        return None
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        # The child's stdout/stderr go into the same capped watchdog.log.
        log_handle = open(LOG_FILE, 'ab')
    except Exception as exc:  # noqa: BLE001 - keep the healer alive
        log('cannot open %s for the server child: %s' % (LOG_FILE, exc))
        return None
    kwargs = {}
    if sys.platform == 'win32':
        kwargs['creationflags'] = CREATE_NO_WINDOW
    else:
        kwargs['start_new_session'] = True
    try:
        proc = subprocess.Popen(
            [str(python), str(SERVER_SCRIPT)],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            close_fds=True,
            **kwargs)
        log('companion server started (pid %d, python %s)'
            % (proc.pid, python))
        return proc
    except Exception as exc:  # noqa: BLE001 - report and retry next cycle
        log('failed to start companion server: %r' % exc)
        return None
    finally:
        try:
            log_handle.close()
        except Exception:  # noqa: BLE001 - best effort
            pass


# =============================================================================
# SECTION 6 - Supervision loop
# =============================================================================
def run_once():
    """One supervision cycle: check health -> start if down -> wait for it."""
    if is_server_healthy():
        return
    log('companion server down - starting it')
    start_server()
    deadline = time.time() + START_TIMEOUT_S
    while time.time() < deadline:
        time.sleep(2)
        if is_server_healthy():
            log('companion server is healthy again')
            return
    log('companion server still not healthy after %ds - retrying next cycle'
        % START_TIMEOUT_S)


def main():
    """Keep the companion server alive forever. Never exits on its own."""
    log('watchdog started (pid %d, project %s)' % (os.getpid(), PROJECT_ROOT))
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            log('watchdog stopped (KeyboardInterrupt)')
            sys.exit(0)
        except Exception as exc:  # noqa: BLE001 - the healer must never die
            log('watchdog cycle failed (ignored, will retry): %r' % exc)
        time.sleep(CHECK_INTERVAL_S)


if __name__ == '__main__':
    main()
