# v2.5.1 - Changelog (YouTube Quality Downloader)

Bug-fix release on top of v2.5.0, delivered after a real-world Windows
failure report. Verified by the full offline test suite and live end-to-end
runs of the companion server.

## 1. The problem (what users actually hit)

A real Windows user moved the project folder to a different location (a
perfectly normal thing to do) and everything fell apart, in this order:

1. **"Fatal error in launcher"** - the `.venv` created by the installer
   contains `pip.exe` / launcher executables that embed the ORIGINAL absolute
   path of the Python interpreter inside the venv. Once the folder moved,
   those launchers pointed at a path that no longer existed, so every
   invocation died with `Fatal error in launcher: Unable to create process`.
   The venv was not corrupted conceptually - it was just full of absolute
   paths, which is how venvs work.
2. **install.py reused the broken venv** - the installer only checked "does
   `.venv` exist?" and then pip-installed into it, so a broken/moved venv was
   reused instead of being repaired. The result: an install that looks
   finished but produces a companion app that cannot start.
3. **"Python was not found"** - a later troubleshooting attempt ran plain
   `python` in a terminal. Windows 10/11 ships a Microsoft Store stub that
   intercepts `python` when no real Python is installed, printing exactly
   that message and opening the Store instead of running anything. Users
   without an installed system Python had no working interpreter at all.

Net effect: a moved folder turned into an unbootable companion app that
required manual Python knowledge to fix - the opposite of the "install-once"
promise from v2.4.0.

## 2. The permanent fix

- **Bundled private Python runtime (Windows needs NO Python anymore)** - the
  package now ships `runtime/python-embed.zip` (the official Python 3.13
  embeddable build, with `python.exe` / `pythonw.exe`) plus
  `runtime/get-pip.py`. `INSTALL_WINDOWS.bat` extracts the zip to
  `runtime/python/` on first install and bootstraps pip from the bundled
  `get-pip.py`. System Python is never required on Windows; the "Python was
  not found" Store stub can no longer break anything.
- **Broken/moved .venv is auto-repaired** - `install.py` now VALIDATES the
  existing `.venv` (interpreter actually runs, pip actually works) instead of
  trusting its existence. A broken or moved venv is automatically deleted and
  recreated from scratch. No user action, no manual `.venv` deletion.
- **pip is always invoked as `python -m pip`** - never as `pip.exe`. The
  `pip.exe` launchers are exactly the files that embed stale absolute paths,
  so bypassing them removes the whole "Fatal error in launcher" class of
  failures, inside the venv and during bootstrap alike.
- **Wrapper bootstrapping with built-in extraction** - the `.bat`/`.sh`
  wrappers and the installer extract the bundled runtime themselves: Windows
  uses PowerShell's `Expand-Archive` (with a `tar` fallback), so no extra
  tools are needed on a fresh Windows machine.
- **Self-healing watchdog** - `server/companion_watchdog.py` resolves the
  interpreter at every (re)start attempt in the order
  `runtime\python\pythonw.exe` -> `.venv\Scripts\pythonw.exe` (validated) ->
  system `python`, so the companion app keeps working even if one link in
  the chain disappears and re-creates what it can.
- **Idempotent autostart re-registration** - re-running the installer after
  moving the project folder simply re-registers the OS autostart entry
  (Windows Task Scheduler task `YouTubeDownloaderCompanion`, macOS
  LaunchAgent `com.youtubeqdl.companion`, Linux systemd user unit
  `youtubeqdl-companion.service`) with the NEW absolute path, replacing the
  stale one. Registration is safe to repeat any number of times.

## 3. How to upgrade

Users with the broken state (moved folder, "Fatal error in launcher",
"Python was not found"): just run the new `INSTALL_WINDOWS.bat` once - it
repairs everything automatically. You do NOT need to delete `.venv`, delete
any files, reinstall Python, or touch a terminal. The installer detects the
broken venv, rebuilds it (or uses the bundled runtime), re-registers the
autostart entry with the current folder path, and starts the companion app.

Users on a healthy v2.5.0 install: run the installer once as well, or simply
keep using the current install - nothing else changes.

## 4. Notes

- `runtime/` folder layout: `runtime/python-embed.zip` (the shipped
  embeddable Python) and `runtime/get-pip.py` are the shipped files;
  `runtime/python/` is created by the installer at first install and is
  safe to delete (it is re-extracted on the next install run). The ZIP and
  `get-pip.py` must stay in the folder when copying or moving the project.
- If you MOVE the project folder after installing, re-run the installer
  once afterwards so the login autostart points to the new path.
- First install needs internet ONCE to pip-install flask + yt-dlp. The
  Python interpreter itself comes from the package, not from the internet.
- macOS and Linux installs are unchanged in this release (they already
  relied on a system Python that stays put); the repair and runtime logic
  is Windows-focused, with the interpreter chain documented in CONTRACT.md.
- Version alignment: `extension/manifest.json` jumps from 2.4.0 straight to
  2.5.1 so the extension and companion server versions match again
  (SERVER_VERSION is also 2.5.1).

## Files changed

- `server/server.py` (v2.5.1 - version constant only)
- `extension/manifest.json` (version 2.5.1)
- `install.py` (venv validation + auto-repair, bundled runtime extraction,
  python -m pip everywhere)
- `INSTALL_WINDOWS.bat`, `start_server.bat`, `update_ytdlp.bat`,
  `UNINSTALL_WINDOWS.bat` (runtime-first interpreter resolution,
  Expand-Archive/tar extraction)
- `server/companion_watchdog.py` (resolve_python order, self-healing restart)
- `runtime/python-embed.zip`, `runtime/get-pip.py` (new, shipped)
- `README.md`, `CONTRACT.md` (this release's documentation)
