# v2.5.2 - Changelog (YouTube Quality Downloader)

Bug-fix release on top of v2.5.1, delivered after a second real-world
Windows failure report. Verified by the full offline test suite and live
end-to-end runs of the companion server.

## 1. The problems the user actually hit

A real Windows user - same profile as the report that shaped v2.5.1 - hit a
cascade of failures, in this order:

1. **Installer traceback `No module named 'venv'`** - the bundled
   embeddable Python ships without the `venv` module, and install.py
   imported it unconditionally at startup. Driven by
   `runtime\python\python.exe`, the installer crashed with a traceback
   instead of installing, leaving the user stuck with system Python
   (often none at all - see the v2.5.1 "Python was not found" story).
2. **schtasks `Access is denied` -> autostart silently OFF** - the Windows
   autostart registration went through Task Scheduler (`schtasks`), which
   needs admin rights. Without them the registration failed, the installer
   moved on, and the user ended up with an app that did not start at login
   and no clear explanation why.
3. **After moving the project folder, errors gave no actionable guidance** -
   the autostart entry still pointed at the OLD path, a stale server from
   the old location could keep owning port 8765, and when video info could
   not be fetched the UI showed a generic message with no hint about the
   real cause (SSL? timeout? bot check?).

## 2. The permanent fix

- **The installer runs natively under the bundled embeddable Python** - the
  `venv` import is lazy, so install.py no longer crashes with
  `No module named 'venv'` when started by the bundled runtime.
- **Autostart via the per-user Startup folder - no admin rights** - Windows
  registration now writes `YouTubeDownloaderCompanion.vbs` into
  `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` (wscript runs
  the resolved interpreter on the watchdog at logon). The old schtasks
  approach that printed "Access is denied" is gone, and any stale
  Task Scheduler task from earlier versions is cleaned up automatically.
- **/health now carries `root` and `pid`; POST /shutdown added** - the
  health payload reports the project folder the running server belongs to
  and its process id; the new POST /shutdown endpoint (local machine only)
  stops the server and writes `server/watchdog.stop`, and the watchdog
  exits when it sees that flag instead of resurrecting the server.
  install.py deletes the flag before starting a fresh server.
- **Deterministic stop chain with PID files** - the server writes
  `server/server.pid` and the watchdog writes `server/watchdog.pid` at
  startup. --uninstall (and stale-server replacement) stops the companion
  in layers: POST /shutdown -> kill by PID file (watchdog FIRST so it
  cannot restart the server mid-shutdown, two rounds) -> kill whatever
  still listens on port 8765 -> delete the stop flag and both PID files.
  A watchdog that is starting up consumes a STALE stop flag, so one
  leftover flag can never permanently disable autostart at future logins.
- **Installer + watchdog detect and replace a server from another folder** -
  by comparing /health `root` with the current project root, a stale
  server started from the OLD location (after the folder moved) is
  replaced automatically instead of silently owning the port.
- **Real yt-dlp errors exposed as `detail`** - /formats business errors may
  now carry a short technical `detail`; the extension appends it to the
  friendly message as "error (detail)", so SSL/timeout problems become
  actionable instead of mysterious.
- **start_server.bat pre-checks and explains** - it deletes a leftover
  `server/watchdog.stop` flag, probes for a real interpreter (bundled
  runtime -> .venv -> `python` -> `py`, only when actually found) instead
  of blindly assuming `python`, reports "already running" via a /health
  probe, and prints a friendly "run INSTALL_WINDOWS.bat first" message
  when no interpreter exists at all.

## 3. Files changed

- `install.py` (lazy venv import, Startup-folder autostart, stale-server
  replacement, layered stop chain with PID files)
- `server/server.py` (v2.5.2 - /health `root`+`pid`, POST /shutdown,
  server.pid, /formats `detail`)
- `server/companion_watchdog.py` (exits on watchdog.stop, stale-flag
  consumption at startup, watchdog.pid, foreign-server detection)
- `extension/background.js` (new offline message, /formats detail
  surfacing)
- `extension/manifest.json` (version 2.5.2)
- `start_server.bat` (interpreter probing, stop-flag + PID-file cleanup,
  /health pre-check, friendly failure message)
- `INSTALL_WINDOWS.bat`, `UNINSTALL_WINDOWS.bat` (explanatory text polish)
- `README.md`, `CONTRACT.md` (documentation sync)
- `CHANGES-v2.5.2.md` (this file)

## 4. Upgrade notes

Just re-run `INSTALL_WINDOWS.bat` once - it registers the Startup-folder
autostart (no admin rights needed), cleans up the old scheduled task
automatically, replaces any stale server from an old project folder, and
starts the current one. You do NOT need to delete `.venv`, run anything as
administrator, or touch a terminal. If you moved the project folder, run
the installer once from the NEW location - that single run repairs
everything. Then reload the extension at `chrome://extensions` to pick up
the v2.5.2 background worker.
