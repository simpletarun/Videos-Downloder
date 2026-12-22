#!/usr/bin/env python3
"""One-command installer for the YouTube Quality Downloader companion app.

Cross-platform (Windows / macOS / Linux), standard library only, Python 3.9+.

What it does:
  1. Verifies the running Python is >= 3.9.
  2. Prepares the Python environment.  On Windows a bundled private Python
     runtime (runtime/python-embed.zip -> runtime/python/) is used when it
     ships with the project, so the app works even with NO Python installed
     on the computer - no virtual environment, no system Python needed.
     Everywhere else an isolated virtual environment is created/kept at
     <project root>/.venv.
  3. Installs the server dependencies (server/requirements.txt).  pip is
     ALWAYS invoked as `<python> -m pip`: the pip.exe launcher inside a
     Windows venv embeds the absolute path of the python that created it
     and fails with "Fatal error in launcher" once the project folder is
     moved or copied - `python -m pip` cannot break that way.
  4. Checks for ffmpeg and prints a warning if it is missing.
  5. Registers an OS-level autostart entry (Windows scheduled task, macOS
     LaunchAgent, or Linux systemd user unit / XDG autostart) so the
     companion starts automatically at every login.  Registration is
     idempotent and always re-written with the CURRENT absolute paths, so
     re-running the installer after moving the project folder cleanly
     re-registers (the old registration pointing at the old location is
     replaced, never duplicated).
  6. Starts everything right now (detached, no console window) and verifies
     that http://127.0.0.1:8765/health answers.

Automatic repair (no user action ever needed): an existing .venv is not
just checked for existence - it is validated (python runs AND pip works).
A broken or moved/copied venv is detected, wiped and rebuilt from scratch;
on Windows files that cannot be deleted (locked by a running process) are
renamed out of the way to a ".venv.broken-<timestamp>" folder that
--uninstall cleans up later.  If pip still fails afterwards, the
environment is rebuilt once more before a friendly error is shown.

Flags:
  --start          Kept for compatibility: start the companion now (the
                   installer already does this at the end of every run).
  --no-autostart   Skip step 5 - nothing is registered with the OS.
  --uninstall      Remove the autostart registration created by this
                   installer (leftover .venv.broken-* repair folders are
                   also removed; downloads, .venv and runtime/ are kept).

Usage:
  python install.py
  python install.py --start
  python install.py --no-autostart
  python install.py --uninstall
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import venv
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

PROJECT_ROOT = Path(__file__).resolve().parent
VENV_DIR = PROJECT_ROOT / ".venv"
SERVER_DIR = PROJECT_ROOT / "server"
REQUIREMENTS = SERVER_DIR / "requirements.txt"
SERVER_SCRIPT = SERVER_DIR / "server.py"
WATCHDOG_SCRIPT = SERVER_DIR / "companion_watchdog.py"
COMPANION_LOG = SERVER_DIR / "watchdog.log"

# Bundled private Python runtime (Windows only).  runtime/python/ is created
# at install time by extracting runtime/python-embed.zip - it is never
# shipped; only the zip and get-pip.py are.
RUNTIME_DIR = PROJECT_ROOT / "runtime"
RUNTIME_ZIP = RUNTIME_DIR / "python-embed.zip"
RUNTIME_PYTHON_DIR = RUNTIME_DIR / "python"
RUNTIME_PYTHON_EXE = RUNTIME_PYTHON_DIR / "python.exe"
RUNTIME_PYTHONW_EXE = RUNTIME_PYTHON_DIR / "pythonw.exe"
RUNTIME_GET_PIP = RUNTIME_DIR / "get-pip.py"

SERVER_URL = "http://127.0.0.1:8765/health"
HEALTH_TIMEOUT_S = 2   # per-request timeout for the /health probe
HEALTH_WAIT_S = 20     # total time to wait for the server to come up

# The trivial "does this interpreter actually run" probe (see probe_python).
PROBE_ARGS = ["-c", "import sys; print(sys.version_info[0])"]
PROBE_TIMEOUT_S = 30

# Autostart registration targets (all designed to be idempotent).
WINDOWS_TASK_NAME = "YouTubeDownloaderCompanion"
MAC_LABEL = "com.youtubeqdl.companion"
MAC_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
LINUX_UNIT_NAME = "youtubeqdl-companion.service"
LINUX_UNIT = Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT_NAME
LINUX_DESKTOP = Path.home() / ".config" / "autostart" / "youtubeqdl-companion.desktop"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def is_windows() -> bool:
    """True when running on Windows (venv layout differs)."""
    return sys.platform.startswith("win")


def is_macos() -> bool:
    """True when running on macOS."""
    return sys.platform == "darwin"


def venv_python() -> Path:
    """Path to the python executable inside the project venv."""
    if is_windows():
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def companion_target() -> tuple[Path, str]:
    """The script the autostart entry / detached start should run.

    Prefers the watchdog (it also restarts the server if it ever dies);
    falls back to server.py directly while companion_watchdog.py does not
    exist yet (e.g. during parallel development).
    """
    if WATCHDOG_SCRIPT.exists():
        return WATCHDOG_SCRIPT, "watchdog"
    return SERVER_SCRIPT, "server"


def fail(message: str, hint: str = "") -> None:
    """Print a friendly error block (with a WHAT TO DO section) and exit."""
    print()
    print("=" * 62)
    print("ERROR: " + message)
    if hint:
        print()
        print("WHAT TO DO")
        print("-" * 62)
        print(hint)
    print("=" * 62)
    sys.exit(1)


def run_streamed(cmd) -> int:
    """Run a command, streaming its output live. Returns the exit code.

    shell=False, no capture: the child inherits our stdout/stderr so the
    user sees pip's progress in real time.  A command that cannot even be
    started (missing/invalid executable) counts as a failure (1).
    """
    try:
        return subprocess.call(cmd)
    except OSError:
        return 1


def run_quiet(cmd) -> int:
    """Run a command hiding its output; return the exit code (never raises)."""
    try:
        return subprocess.call(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return 1  # e.g. launchctl / systemctl / schtasks not available


# --------------------------------------------------------------------------
# Interpreter probing / validation (the heart of the auto-repair)
# --------------------------------------------------------------------------

def probe_python(exe: Path, args: list[str] | None = None) -> bool:
    """True when `exe` actually RUNS and answers a trivial import probe.

    Existence of a file is not proof that it works (moved/copied venvs keep
    all their files but cannot start; the Windows Store 'python' stub prints
    an ad instead of running).  This probe runs the interpreter with
    `-c 'import sys; print(sys.version_info[0])'` and demands exit code 0
    plus a sane, digit-bearing first output line.  Never raises: any OSError
    (missing exe, "Fatal error in launcher"), timeout or garbage output
    counts as a failed probe.
    """
    if args is None:
        args = PROBE_ARGS
    try:
        proc = subprocess.run(
            [str(exe), *args],
            capture_output=True, text=True, errors="replace",
            timeout=PROBE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    if proc.returncode != 0:
        return False
    lines = (proc.stdout or "").strip().splitlines()
    return bool(lines) and any(ch.isdigit() for ch in lines[0])


def validate_venv() -> bool:
    """True when the project .venv python exists AND runs AND pip works.

    This is what makes automatic repair possible: a venv that was moved,
    copied or half-deleted still LOOKS alive on disk but fails either the
    interpreter probe or the `-m pip --version` probe.
    """
    exe = venv_python()
    if not exe.exists():
        return False
    if not probe_python(exe):
        return False
    return run_quiet([str(exe), "-m", "pip", "--version"]) == 0


# --------------------------------------------------------------------------
# Bundled private Python runtime (Windows only)
# --------------------------------------------------------------------------

def runtime_zip_present() -> bool:
    """True when this copy of the project ships the bundled Windows runtime."""
    return is_windows() and (RUNTIME_ZIP.exists() or RUNTIME_PYTHON_DIR.exists())


def use_runtime() -> bool:
    """True when dependencies go straight into the bundled runtime (no venv).

    Requires the extracted python.exe to run AND to have working pip - the
    state prepare_python_environment() guarantees on Windows.  On non-Windows
    systems this is always False (the shipped zip is a Windows build).
    """
    if not is_windows():
        return False
    if not RUNTIME_PYTHON_EXE.exists() or not probe_python(RUNTIME_PYTHON_EXE):
        return False
    return run_quiet([str(RUNTIME_PYTHON_EXE), "-m", "pip", "--version"]) == 0


def is_runtime_python(exe: Path) -> bool:
    """True when `exe` is the bundled runtime interpreter."""
    try:
        return Path(exe).resolve() in {RUNTIME_PYTHON_EXE, RUNTIME_PYTHONW_EXE}
    except OSError:
        return False


def _patch_runtime_pth() -> bool:
    """Enable site-packages in the embeddable runtime (python3XX._pth).

    The shipped ._pth file keeps the embeddable package isolated, so pip and
    everything it installs stay invisible until it is patched.  The patched
    file keeps the original python3XX.zip line and adds '.', 'Lib\\site-packages'
    and 'import site'.  Idempotent (rewrites the same content every time).
    """
    try:
        matches = sorted(RUNTIME_PYTHON_DIR.glob("python3*._pth"))
        if not matches:
            # Full (non-embeddable) layout: site handling already works.
            return True
        pth = matches[0]
        original = pth.read_text(encoding="utf-8", errors="replace")
        zip_line = pth.stem + ".zip"  # e.g. python313._pth -> python313.zip
        for line in original.splitlines():
            stripped = line.strip()
            if re.fullmatch(r"python3\d+\.zip", stripped):
                zip_line = stripped  # keep the original zip line
                break
        pth.write_text(
            zip_line + "\n.\nLib\\site-packages\nimport site\n",
            encoding="utf-8",
        )
        return True
    except OSError:
        return False


def ensure_runtime_pip() -> bool:
    """Probe `-m pip` inside the bundled runtime; bootstrap it if missing."""
    if run_quiet([str(RUNTIME_PYTHON_EXE), "-m", "pip", "--version"]) == 0:
        return True
    if not RUNTIME_GET_PIP.exists():
        print("      runtime/get-pip.py is missing - cannot bootstrap pip.")
        return False
    print("      Bootstrapping pip into the bundled runtime ...")
    if run_streamed([str(RUNTIME_PYTHON_EXE), str(RUNTIME_GET_PIP)]) != 0:
        return False
    return run_quiet([str(RUNTIME_PYTHON_EXE), "-m", "pip", "--version"]) == 0


def ensure_runtime_python() -> bool:
    """Windows: make runtime/python/python.exe usable (extract+patch+pip).

    Returns True when the bundled interpreter runs and has working pip.
    Never raises and never touches anything outside runtime/python/.
    """
    if not RUNTIME_PYTHON_EXE.exists() or not probe_python(RUNTIME_PYTHON_EXE):
        if not RUNTIME_ZIP.exists():
            return False
        print(f"      Extracting the bundled Python runtime into {RUNTIME_PYTHON_DIR} ...")
        try:
            RUNTIME_PYTHON_DIR.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(RUNTIME_ZIP) as zf:
                zf.extractall(RUNTIME_PYTHON_DIR)
        except Exception as exc:  # noqa: BLE001 - fall back to a normal venv
            print(f"      Could not extract the bundled runtime: {exc}")
            return False
        if not _patch_runtime_pth():
            print("      Could not prepare the bundled runtime (._pth file).")
            return False
    else:
        _patch_runtime_pth()  # idempotent; keeps the file correct after updates

    if not probe_python(RUNTIME_PYTHON_EXE):
        print("      The bundled runtime python.exe does not run on this machine.")
        return False
    return ensure_runtime_pip()


# --------------------------------------------------------------------------
# Python selection chain (used by autostart + start-now)
# --------------------------------------------------------------------------

def pick_python() -> Path:
    """Interpreter for the companion, in strict order of preference:

    1. the bundled runtime python (Windows only, when prepared and healthy),
    2. the project .venv python - only when it VALIDATES (runs AND pip works),
    3. the interpreter running this installer (always exists).
    """
    if use_runtime():
        return RUNTIME_PYTHON_EXE
    if validate_venv():
        return venv_python()
    return Path(sys.executable)


def background_python() -> Path:
    """Like pick_python(), but for background/GUI use.

    On Windows pythonw.exe is preferred (no console window pops up):
    runtime\\python\\pythonw.exe, then .venv\\Scripts\\pythonw.exe, then the
    same chain as pick_python().
    """
    if use_runtime():
        if RUNTIME_PYTHONW_EXE.exists() and probe_python(RUNTIME_PYTHONW_EXE):
            return RUNTIME_PYTHONW_EXE
        return RUNTIME_PYTHON_EXE
    if is_windows():
        pythonw = VENV_DIR / "Scripts" / "pythonw.exe"
        if pythonw.exists() and probe_python(pythonw) and validate_venv():
            return pythonw
    if validate_venv():
        return venv_python()
    return Path(sys.executable)


def chosen_python() -> tuple[Path, str]:
    """The interpreter dependencies are installed into: (path, mode).

    mode is 'runtime' (bundled Windows runtime, no venv) or 'venv'.  Always
    called after prepare_python_environment(), which guarantees one of the
    two is usable - the fail() below is only a safety net.
    """
    if use_runtime():
        return RUNTIME_PYTHON_EXE, "runtime"
    if validate_venv():
        return venv_python(), "venv"
    fail(
        "No usable Python environment could be prepared.",
        hint=(
            "Re-run this installer - it rebuilds a broken or moved .venv\n"
            "automatically.  If the problem persists, delete the .venv\n"
            f"folder ({VENV_DIR}) and run the installer once more."
        ),
    )
    raise SystemExit(1)  # unreachable; keeps type checkers happy


# --------------------------------------------------------------------------
# venv destruction / creation (automatic repair building blocks)
# --------------------------------------------------------------------------

def destroy_venv() -> None:
    """Delete a broken .venv; rename it out of the way when files are locked.

    On Windows a running process (e.g. the autostart task from before the
    folder move) can keep venv files locked, so rmtree alone may fail.
    Renaming the folder to ".venv.broken-<timestamp>" always works and the
    leftover is cleaned up by --uninstall.
    """
    shutil.rmtree(VENV_DIR, ignore_errors=True)
    if not VENV_DIR.exists():
        return
    # Files are still locked (typically Windows).  Best effort: rename.
    for attempt in range(5):
        suffix = f"-{attempt}" if attempt else ""
        broken = VENV_DIR.with_name(f".venv.broken-{int(time.time())}{suffix}")
        try:
            os.replace(VENV_DIR, broken)
            print(f"      Some .venv files were locked - moved them to "
                  f"{broken.name} (removed later by --uninstall).")
            return
        except OSError:
            continue
    print("      WARNING: the old .venv could not be fully removed - "
          "continuing anyway.")


def _create_fresh_venv() -> None:
    """Create a brand-new .venv (with pip) and validate it; fail if broken."""
    try:
        # with_pip=True makes sure pip is bootstrapped inside the venv.
        venv.create(str(VENV_DIR), with_pip=True)
    except Exception as exc:  # noqa: BLE001 - report anything that goes wrong
        fail(
            f"Could not create the virtual environment: {exc}",
            hint=(
                "On Debian/Ubuntu you may need:  sudo apt install python3-venv\n"
                "Alternatively create it manually:  python -m venv .venv"
            ),
        )
    if not validate_venv():
        fail(
            "The virtual environment was created but is not usable "
            "(its python or pip does not run).",
            hint=(
                "Run this installer again - a partial .venv is wiped and\n"
                f"rebuilt automatically.  If it keeps failing, delete {VENV_DIR}\n"
                "and try once more (also check antivirus exclusions)."
            ),
        )
    print(f"      Created a fresh {VENV_DIR}")


# --------------------------------------------------------------------------
# Install steps
# --------------------------------------------------------------------------

def check_python_version() -> None:
    """Step 1: refuse to run on Python < 3.9."""
    print("[1/6] Checking Python version ...")
    if sys.version_info < (3, 9):
        fail(
            f"Python 3.9 or newer is required, but you are running "
            f"{sys.version_info.major}.{sys.version_info.minor}.",
            hint=(
                "Install a newer Python from https://www.python.org/downloads/\n"
                "or via your package manager, then run this script again."
            ),
        )
    print(f"      Found Python {sys.version_info.major}.{sys.version_info.minor}"
          f".{sys.version_info.micro} - OK")


def prepare_python_environment() -> None:
    """Step 2: guarantee a working interpreter for the app.

    Windows with the bundled runtime: extract + patch + pip bootstrap, no
    system Python and no venv involved.  Otherwise: reuse a healthy .venv,
    auto-repair a broken/moved one, or create a fresh one.
    """
    print("[2/6] Preparing the Python environment ...")

    if RUNTIME_ZIP.exists() and not is_windows():
        print("      Note: runtime/ holds a Windows-only bundled Python - on")
        print("      this operating system it is ignored and a .venv is used.")

    if runtime_zip_present():
        if ensure_runtime_python():
            print("      Using the bundled Python runtime - no system Python needed.")
            if VENV_DIR.exists():
                print("      Note: the old .venv folder is no longer used - you can")
                print("      delete it to free space (or leave it, it is harmless).")
            return
        print("      The bundled runtime could not be prepared here -")
        print("      falling back to a regular virtual environment.")

    if VENV_DIR.exists():
        if validate_venv():
            print(f"      {VENV_DIR} already exists and is healthy - reusing it.")
            return
        print("      Found a broken or moved virtual environment - repairing it")
        print("      automatically (no action needed).")
        destroy_venv()

    _create_fresh_venv()


def install_dependencies() -> None:
    """Step 3: pip install -r server/requirements.txt into the chosen Python.

    pip is ALWAYS invoked as `<python> -m pip` (see module docstring for why
    the pip.exe launcher must never be used).  On failure the environment is
    rebuilt automatically (venv mode) and the install is retried once before
    a friendly error is shown.
    """
    print("[3/6] Installing Python dependencies (flask, yt-dlp) ...")
    if not REQUIREMENTS.exists():
        fail(
            f"Requirements file not found: {REQUIREMENTS}",
            hint="Make sure you run this installer from the project root "
                 "(the folder that contains server/, extension/, install.py).",
        )

    python_exe, mode = chosen_python()
    if mode == "runtime":
        print("      Installing straight into the bundled Python runtime.")
    cmd = [str(python_exe), "-m", "pip", "install", "-r", str(REQUIREMENTS)]

    exit_code = run_streamed(cmd)
    if exit_code != 0:
        print()
        print("      pip failed - running the automatic repair once ...")
        if mode == "venv":
            # A broken/moved venv is the most common cause: rebuild it.
            print("      Rebuilding the virtual environment from scratch ...")
            destroy_venv()
            _create_fresh_venv()
            python_exe, mode = chosen_python()
            cmd = [str(python_exe), "-m", "pip",
                   "install", "-r", str(REQUIREMENTS)]
        exit_code = run_streamed(cmd)  # retry once (both modes)

    if exit_code != 0:
        fail(
            f"Dependency installation failed (exit code {exit_code}).",
            hint=(
                "Common causes:\n"
                "  - No internet access (pip could not reach pypi.org)\n"
                "  - A proxy or firewall blocking pypi.org / files.pythonhosted.org\n"
                "  - Antivirus software blocking pip downloads\n"
                "Fix the network issue and run this installer again - it will\n"
                "repair the environment automatically."
            ),
        )

    if run_quiet([str(python_exe), "-c", "import flask, yt_dlp"]) != 0:
        fail(
            "flask / yt-dlp are installed but cannot be imported.",
            hint=(
                "This points at a damaged environment.  Run this installer\n"
                "again - it rebuilds the environment automatically."
            ),
        )
    print("      Dependencies installed and verified - OK.")


def check_ffmpeg() -> None:
    """Step 4: warn (but do not abort) when ffmpeg is missing."""
    print("[4/6] Checking for ffmpeg ...")
    if shutil.which("ffmpeg"):
        print("      ffmpeg found - high qualities (up to 4K) and MP3 "
              "conversion are available.")
        return

    print()
    print("*" * 62)
    print("WARNING: ffmpeg was not found on your PATH.")
    print()
    print("Without ffmpeg this project still works, but only lower")
    print("quality 'progressive' streams can be downloaded and MP3 audio")
    print("conversion is NOT available (no stream merging / transcoding).")
    print()
    print("To unlock 1080p+ video downloads and MP3, install ffmpeg:")
    print("  - Windows:  choco install ffmpeg   |   winget install ffmpeg")
    print("              (or download from https://ffmpeg.org/download.html)")
    print("  - macOS:    brew install ffmpeg")
    print("  - Linux:    sudo apt install ffmpeg   (Debian/Ubuntu)")
    print()
    print("It is auto-detected the next time you start the server.")
    print("*" * 62)
    print()


# --------------------------------------------------------------------------
# Step 5: OS-level autostart registration
# --------------------------------------------------------------------------

def register_autostart() -> bool:
    """Step 5: register the autostart entry for the current OS (best effort).

    Returns True when a registration is in place.  Never aborts the
    installer: a failed registration only means the user has to start the
    companion manually, so we print a clear note and continue.  Re-running
    the installer cleanly re-registers with the current absolute paths.
    """
    print("[5/6] Registering automatic start at login ...")
    target, kind = companion_target()
    if kind == "server":
        print("      NOTE: server/companion_watchdog.py is not present yet -")
        print("      registering server.py directly instead (the watchdog")
        print("      will be picked up the next time the installer runs).")

    if is_windows():
        return _register_windows(target)
    if is_macos():
        return _register_macos(target)
    if sys.platform.startswith("linux"):
        return _register_linux(target)

    print(f"      Unsupported platform '{sys.platform}' - skipping "
          "autostart registration.")
    print("      Start the companion manually if needed "
          f"({pick_python()} server/server.py).")
    return False


def _register_windows(target: Path) -> bool:
    """Windows: a scheduled task that runs at every logon (no admin needed
    for per-user onlogon tasks).  /f overwrites, so re-running is safe and
    cleanly re-registers after the project folder has been moved."""
    python_exe = background_python()
    if is_runtime_python(python_exe):
        print("      Using the bundled Python runtime - no system Python is needed.")
    cmd = [
        "schtasks", "/create", "/f",
        "/tn", WINDOWS_TASK_NAME,
        "/sc", "onlogon",
        "/tr", f'"{python_exe}" "{target}"',
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace",
        )
        ok = result.returncode == 0
        reason = " ".join(((result.stderr or result.stdout) or "").split())[:120]
    except OSError as exc:
        ok, reason = False, str(exc)

    if ok:
        print(f"      Windows will start the companion at every login "
              f"(scheduled task '{WINDOWS_TASK_NAME}').")
        return True

    print(f"      Could not register the autostart task ({reason or 'schtasks failed'}).")
    print("      Fallback: the companion will not start by itself - double-click")
    print("      start_server.bat after each login instead.")
    return False


def _register_macos(target: Path) -> bool:
    """macOS: a per-user launchd LaunchAgent in ~/Library/LaunchAgents.
    Unloading before loading keeps re-runs idempotent."""
    python_exe = pick_python()
    plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{xml_escape(MAC_LABEL)}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{xml_escape(str(python_exe))}</string>
    <string>{xml_escape(str(target))}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>WorkingDirectory</key>
  <string>{xml_escape(str(PROJECT_ROOT))}</string>
  <key>StandardOutPath</key>
  <string>{xml_escape(str(COMPANION_LOG))}</string>
  <key>StandardErrorPath</key>
  <string>{xml_escape(str(COMPANION_LOG))}</string>
</dict>
</plist>
"""
    try:
        MAC_PLIST.parent.mkdir(parents=True, exist_ok=True)
        MAC_PLIST.write_text(plist, encoding="utf-8")
    except OSError as exc:
        print(f"      Could not write {MAC_PLIST}: {exc}")
        return False

    # Unload first so re-running the installer never starts the agent twice.
    run_quiet(["launchctl", "unload", str(MAC_PLIST)])
    if run_quiet(["launchctl", "load", str(MAC_PLIST)]) != 0:
        print(f"      Could not load the LaunchAgent ({MAC_PLIST}) - "
              "it will still start at the next login.")
    run_quiet(["launchctl", "list", MAC_LABEL])  # best-effort verification
    print(f"      macOS will start the companion at every login "
          f"(LaunchAgent '{MAC_LABEL}').")
    return True


def _systemd_user_available() -> bool:
    """True when a usable systemd user instance exists (real Linux desktops;
    false inside containers / WSL without systemd)."""
    if not os.environ.get("XDG_RUNTIME_DIR"):
        return False
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-system-running"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    state = (proc.stdout or "").strip().lower()
    # 'degraded' still means a working systemd user instance.
    return proc.returncode == 0 or state in {"running", "degraded"}


def _register_linux(target: Path) -> bool:
    """Linux: a systemd user service when systemd is available, otherwise an
    XDG autostart .desktop entry (GNOME / KDE / most desktops)."""
    python_exe = pick_python()
    if _systemd_user_available():
        unit = (
            "[Unit]\n"
            "Description=YouTube Quality Downloader companion\n"
            "\n"
            "[Service]\n"
            f"ExecStart=\"{python_exe}\" \"{target}\"\n"
            f"WorkingDirectory={PROJECT_ROOT}\n"
            "Restart=always\n"
            "RestartSec=10\n"
            "\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        try:
            LINUX_UNIT.parent.mkdir(parents=True, exist_ok=True)
            LINUX_UNIT.write_text(unit, encoding="utf-8")
        except OSError as exc:
            print(f"      Could not write {LINUX_UNIT}: {exc}")
            return False
        run_quiet(["systemctl", "--user", "daemon-reload"])
        if run_quiet(["systemctl", "--user", "enable", "--now",
                      LINUX_UNIT_NAME]) != 0:
            print("      Could not enable the systemd user service "
                  f"({LINUX_UNIT_NAME}).")
            return False
        print(f"      Linux will start the companion at every login "
              f"(systemd user unit '{LINUX_UNIT_NAME}').")
        return True

    # Fallback for systems without a systemd user instance.
    desktop = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=YouTube Quality Downloader Companion\n"
        "Comment=Keeps the local download server running\n"
        f"Exec=\"{python_exe}\" \"{target}\"\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    try:
        LINUX_DESKTOP.parent.mkdir(parents=True, exist_ok=True)
        LINUX_DESKTOP.write_text(desktop, encoding="utf-8")
    except OSError as exc:
        print(f"      Could not write {LINUX_DESKTOP}: {exc}")
        return False
    print(f"      Linux will start the companion at every login "
          f"(autostart entry '{LINUX_DESKTOP.name}').")
    print("      NOTE: no systemd user session was detected, so the desktop "
          "autostart entry is used instead of a systemd service.")
    return True


# --------------------------------------------------------------------------
# Step 6: start everything right now
# --------------------------------------------------------------------------

def _health_payload() -> dict | None:
    """GET /health and parse the JSON; None when the server is not up."""
    try:
        with urllib.request.urlopen(SERVER_URL, timeout=HEALTH_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.HTTPError, urllib.error.URLError,
            OSError, ValueError):
        return None


def _spawn_detached(python_exe: Path, target: Path) -> None:
    """Start the companion fully detached from this installer process.

    Output goes to server/watchdog.log (the same file the macOS LaunchAgent
    uses), so nothing pops up on screen and the log is in a known place.
    """
    log_handle = open(COMPANION_LOG, "ab")
    extra: dict = {}
    if is_windows():
        extra["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        extra["start_new_session"] = True  # survives the installer exiting
    try:
        subprocess.Popen(
            [str(python_exe), str(target)],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            cwd=str(PROJECT_ROOT),
            close_fds=True,
            **extra,
        )
    finally:
        log_handle.close()


def _print_running(payload: dict | None) -> None:
    """Print the success block including the downloads folder path."""
    downloads_dir = None
    if isinstance(payload, dict):
        downloads_dir = payload.get("downloads_dir")
    if not downloads_dir:
        downloads_dir = Path.home() / "Downloads"
    print()
    print("      SUCCESS - the companion server is running.")
    print("      Server URL : http://127.0.0.1:8765")
    print(f"      Downloads  : {downloads_dir}")


def start_everything_now() -> None:
    """Step 6: launch the companion detached NOW and verify /health.

    Prefers the watchdog; falls back to server.py directly while
    companion_watchdog.py does not exist yet.  Idempotent: when the server
    already answers /health, nothing new is started.
    """
    print("[6/6] Starting the companion app now ...")

    already = _health_payload()
    if already is not None:
        print("      The companion is already running - nothing to start.")
        _print_running(already)
        return

    target, kind = companion_target()
    python_exe = background_python()
    if not python_exe.exists() or not probe_python(python_exe):
        print(f"      No working Python interpreter was found (tried: {python_exe}).")
        print()
        print("      WHAT TO DO")
        print("      - Run this installer again; it rebuilds the environment")
        print("        automatically.")
        print("      - Or start the server manually (see NEXT STEPS below).")
        return

    what = "watchdog" if kind == "watchdog" else "server"
    try:
        _spawn_detached(python_exe, target)
    except OSError as exc:
        print(f"      Could not start the {what}: {exc}")
        print()
        print("      WHAT TO DO")
        print("      - Check the log at " + str(COMPANION_LOG))
        print("      - Or start the server manually (see NEXT STEPS below).")
        return
    print(f"      Launched the {what} in the background - "
          f"waiting for the server to answer (up to {HEALTH_WAIT_S}s) ...")

    deadline = time.time() + HEALTH_WAIT_S
    payload = None
    while time.time() < deadline:
        payload = _health_payload()
        if payload is not None:
            break
        time.sleep(1)

    if payload is not None:
        _print_running(payload)
        return

    print()
    print(f"      The server did not answer within {HEALTH_WAIT_S} seconds.")
    print()
    print("      WHAT TO DO")
    print(f"      - Check the log at {COMPANION_LOG}.")
    print("      - Make sure nothing else on this computer uses port 8765.")
    print("      - Run this installer again; a broken environment is repaired")
    print("        automatically.")
    print("      - You can also start the server manually (see NEXT STEPS).")


def start_server() -> None:
    """Legacy --start handler: everything now delegates to step 6.

    start_everything_now() is idempotent, so calling it again just reports
    that the companion is already running.
    """
    print()
    start_everything_now()


# --------------------------------------------------------------------------
# Uninstall (--uninstall)
# --------------------------------------------------------------------------

def uninstall_autostart() -> None:
    """Remove the autostart registration(s) created by this installer.

    Idempotent and never raises: missing registrations simply report
    'not registered - nothing to do'.  Downloads, the .venv and the bundled
    runtime/ folder are kept.  Leftover '.venv.broken-*' folders from
    automatic repairs are also removed (best effort).
    """
    print("=" * 62)
    print("  YouTube Quality Downloader - uninstall automatic start")
    print("=" * 62)
    print()

    removed: list[str] = []

    if is_windows():
        if run_quiet(["schtasks", "/delete", "/f", "/tn",
                      WINDOWS_TASK_NAME]) == 0:
            removed.append(f"scheduled task '{WINDOWS_TASK_NAME}'")

    elif is_macos():
        if MAC_PLIST.exists():
            run_quiet(["launchctl", "unload", str(MAC_PLIST)])
            try:
                MAC_PLIST.unlink()
                removed.append(f"LaunchAgent file {MAC_PLIST}")
            except OSError as exc:
                print(f"  Could not delete {MAC_PLIST}: {exc}")
        run_quiet(["launchctl", "remove", MAC_LABEL])  # best effort

    elif sys.platform.startswith("linux"):
        if LINUX_UNIT.exists():
            # disable --now also stops the service; ignore errors (e.g. no
            # systemd user session right now) and always remove the file.
            run_quiet(["systemctl", "--user", "disable", "--now",
                       LINUX_UNIT_NAME])
            try:
                LINUX_UNIT.unlink()
                removed.append(f"systemd user unit {LINUX_UNIT}")
            except OSError as exc:
                print(f"  Could not delete {LINUX_UNIT}: {exc}")
            run_quiet(["systemctl", "--user", "daemon-reload"])
        if LINUX_DESKTOP.exists():
            try:
                LINUX_DESKTOP.unlink()
                removed.append(f"autostart entry {LINUX_DESKTOP}")
            except OSError as exc:
                print(f"  Could not delete {LINUX_DESKTOP}: {exc}")

    # Leftover repair folders from automatic venv repair (best effort).
    broken_gone = 0
    for folder in sorted(PROJECT_ROOT.glob(".venv.broken-*")):
        if not folder.is_dir():
            continue
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            print(f"  NOTE: {folder.name} is still in use (some files are")
            print("  locked) - it is harmless and can be deleted later.")
        else:
            broken_gone += 1
    if broken_gone:
        removed.append(f"{broken_gone} leftover '.venv.broken-*' repair folder(s)")

    if removed:
        for item in removed:
            print(f"  Removed: {item}")
    else:
        print("  Not registered - nothing to do.")

    print()
    kept = "your downloaded files and the .venv"
    if RUNTIME_DIR.exists():
        kept += " and the bundled Python runtime (runtime/)"
    print(f"  Kept: {kept} - nothing else was deleted.")
    print("  If the server is still running right now, it stops at your next")
    print("  logout/restart and will NOT come back automatically.")
    print()


# --------------------------------------------------------------------------
# Final instructions
# --------------------------------------------------------------------------

def print_next_steps(autostart_registered: bool) -> None:
    """Final instructions for the user (extension setup + reassurance)."""
    print()
    print("=" * 62)
    if autostart_registered:
        print("Setup complete. The companion app now starts automatically")
        print("every time you turn on your computer - you never need to")
        print("open a .bat file again.")
    else:
        print("Setup complete. (Automatic start at login is OFF - start the")
        print("companion manually when needed, or re-run this installer")
        print("without --no-autostart to enable it.)")
    print("=" * 62)
    print()
    print("NEXT STEPS")
    print("-" * 62)
    print("  (a) Load the extension in Chrome:")
    print("        1. Open chrome://extensions")
    print("        2. Enable 'Developer mode' (top-right toggle)")
    print("        3. Click 'Load unpacked' and select the 'extension'")
    print("           folder inside this project")
    print()
    print("  (b) Go to any YouTube video and use the red download button")
    print("      on the page, or the toolbar popup, to pick a quality and")
    print("      download.")
    print("-" * 62)
    print()
    print("HOW TO UNDO")
    print("-" * 62)
    print("  To remove the automatic start (your downloads and the .venv")
    if is_windows():
        print("  are kept): double-click UNINSTALL_WINDOWS.bat")
    else:
        print("  are kept): run  ./UNINSTALL_MAC_LINUX.sh")
    print("  (or: python install.py --uninstall)")
    print("-" * 62)
    print()
    print("GOOD TO KNOW")
    print("-" * 62)
    print("  - The companion server is running in the background right now.")
    if autostart_registered:
        print("  - It starts automatically at every login - no .bat file")
        print("    needed, ever.")
    else:
        print("  - It was NOT registered to start at login (--no-autostart).")
    print("  - If you ever move or copy this project folder, just run this")
    print("    installer once more - it repairs everything automatically.")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install the YouTube Quality Downloader companion app."
    )
    parser.add_argument(
        "--start",
        action="store_true",
        help="start the companion immediately (the installer always does "
             "this at the end; kept for compatibility)",
    )
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        help="do not register automatic start at login",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the automatic-start registration (keeps downloads, the "
             ".venv and runtime/) and clean up leftover .venv.broken-* "
             "repair folders, then exit",
    )
    args = parser.parse_args()

    if args.uninstall:
        uninstall_autostart()
        return

    print("=" * 62)
    print("  YouTube Quality Downloader - installer")
    print("=" * 62)
    print()

    check_python_version()
    prepare_python_environment()
    install_dependencies()
    check_ffmpeg()

    if args.no_autostart:
        print("[5/6] Skipping automatic-start registration (--no-autostart).")
        autostart_registered = False
    else:
        autostart_registered = register_autostart()

    start_everything_now()

    if args.start:
        # Legacy flag: step 6 above already started everything, and
        # start_everything_now() is idempotent - nothing more to do.
        print()
        print("      (--start given - the companion was already started in "
              "step 6/6 above.)")

    print_next_steps(autostart_registered)


if __name__ == "__main__":
    main()
