# Shared Contracts (all agents MUST implement exactly these)

Project: Chrome MV3 extension + local Python companion server (yt-dlp) that
downloads YouTube videos and Shorts with user-chosen quality (v2 adds
subtitles, playlists, batch URLs, a 3-slot download pool and cancellation;
v2.1 adds real size estimates, a fixed download folder, faster info loading
and hardened background-worker retries; v2.2 adds an automatic FFmpeg
installer, save-path surfacing and client state persistence that survives
service-worker restarts; v2.3 adds a clear-finished-jobs endpoint
(POST /jobs/clear), an auto-caption subtitle fix with always-saved sidecar
files, partial-file cleanup on cancel/failure and a separate on-page
"Quick download" button toggle; v2.4.0 makes the companion app
install-once - one-click OS installers register an autostart entry, a
stdlib-only watchdog keeps the server alive, server.py gains a
single-instance guard, and the popup/panel auto-retry (with a setup card)
while the companion app is offline; v2.5.1 makes the Windows install
self-contained and self-repairing - a bundled private Python runtime
removes the system-Python requirement, a broken/moved .venv is auto-recreated
(installer permanence fix), pip is always invoked as `python -m pip`, and
autostart re-registration is idempotent).

## Server REST API (base http://127.0.0.1:8765, JSON everywhere)

All error responses: HTTP 200 with `{"ok": false, "error": "<human message>"}`
(except unknown job => HTTP 404 with same shape). CORS headers on EVERY response:
`Access-Control-Allow-Origin: *`, `Access-Control-Allow-Headers: Content-Type`,
`Access-Control-Allow-Methods: GET, POST, OPTIONS`. OPTIONS => 204.

### GET /health
```json
{"ok": true, "version": "2.5.1", "yt_dlp": "2026.11.23", "ffmpeg": true, "js_runtime": "node",
 "ffmpeg_status": "ready", "ffmpeg_progress": null,
 "downloads_dir": "/home/user/Downloads", "ytdlp_latest": "2026.11.23", "ytdlp_outdated": false}
```
`js_runtime` may be `null` (no JS runtime found) - UIs may show a hint to
install Deno for the best quality availability. `ytdlp_latest` comes from a
cached PyPI lookup (may be `null` offline); `ytdlp_outdated` compares it with
the installed version. v2.2: `ffmpeg_status` is one of `unknown` | `ready` |
`missing` | `fetching` | `failed` | `disabled`, and `ffmpeg_progress` is an
int percent (0-100) while `ffmpeg_status` is `fetching`, else `null` - it
drives the "FFmpeg installing (X%)..." hints while the automatic FFmpeg
install runs. v2.4.0: the /health shape is UNCHANGED (no new fields) and
/health is additionally what the
single-instance guard probes at startup and the watchdog probes every 10 s
(see **v2.4.0 lifecycle** below). v2.5.1: the shape is STILL unchanged; the
`version` string now reads "2.5.1".

### POST /formats   body {"url": "https://www.youtube.com/watch?v=ID"}
Accepted URL forms: `youtube.com/watch?v=ID`, `youtube.com/shorts/ID`,
`youtube.com/live/ID`, `youtube.com/embed/ID`, `youtu.be/ID` (the 11-char id
is what matters).
```json
{
  "ok": true,
  "video_id": "ID",
  "title": "Video title",
  "channel": "Channel name",
  "duration": 213,
  "thumbnail": "https://i.ytimg.com/vi/ID/hqdefault.jpg",
  "ffmpeg": true,
  "ffmpeg_fetching": false,
  "ffmpeg_progress": null,
  "download_dir": "/home/user/Downloads",
  "subtitles": [{"lang": "en", "name": "English", "auto": false},
               {"lang": "hi", "name": "Hindi", "auto": true}],
  "formats": [
    {"quality": "1080p", "height": 1080, "fps": 30, "ext": "mp4", "filesize_mb": 184.2,
     "size_estimated": true,
     "selector": "bestvideo[height<=1080]+bestaudio/best[height<=1080]", "mode": "video"}
  ],
  "audio": [
    {"quality": "MP3 320kbps", "ext": "mp3", "filesize_mb": 8.5, "size_estimated": true, "selector": "bestaudio", "mode": "audio"},
    {"quality": "WAV (lossless)", "ext": "wav", "filesize_mb": 37.6, "size_estimated": true, "selector": "bestaudio", "mode": "audio"},
    {"quality": "Opus", "ext": "opus", "filesize_mb": 3.4, "size_estimated": true, "selector": "bestaudio", "mode": "audio"},
    {"quality": "M4A (AAC)", "ext": "m4a", "filesize_mb": 3.4, "size_estimated": true, "selector": "bestaudio", "mode": "audio"},
    {"quality": "Original audio (m4a)", "ext": "m4a", "filesize_mb": 3.4, "size_estimated": true, "selector": "bestaudio", "mode": "audio"}
  ]
}
```
`formats` sorted by height DESC; one entry per distinct height; storyboard
thumbnail pseudo-formats are filtered out. v2.1: `filesize_mb` is the exact
stream size when the player client provides one, otherwise a bitrate x
duration estimate (`size_estimated: true`) - so video rows always show a size
for normal videos (`null` only without a known duration, e.g. live streams);
merged downloads include the audio stream's size; MP3 sizes are estimated from
the TARGET bitrate (320 > 192 > 128), WAV from the PCM rate, and Opus/M4A/
Original reuse the source audio stream's size. When ffmpeg is absent, video
selectors become `best[height<=H]/best` and the conversion audio entries
(MP3/WAV/Opus/M4A) are omitted. Each subtitles item carries `name` - the full English language name (null when unknown; v2.5). `subtitles` lists manual tracks first, then
auto-generated ones (capped at 60).

v2.2 fields: `download_dir` is the folder downloads are saved to,
`ffmpeg_fetching` is true while the automatic FFmpeg install is running and
`ffmpeg_progress` is the install percent (or null). Video entries may carry
the optional field `needs_ffmpeg: true` - present only when ffmpeg is
unavailable AND the entry's height is above 720 (those entries cannot be
downloaded until ffmpeg is installed).

v2.1 speed behaviour: the player-client chain starts with android/ios (fast),
then yt-dlp defaults, then web_safari/web, web_embedded/mweb/tv, android_vr.
A client that answers with only a stripped-down format list (max height < 480)
is treated as degraded and the chain keeps looking. Successful single-video
responses are cached in-process for 10 minutes per video id (bounded), so
re-opening a video is instant even after a service-worker restart.

### POST /formats   body {"url": "<playlist url>", "playlist": true}
```json
{"ok": true, "playlist": true, "title": "Playlist name", "count": 42,
 "truncated": false, "entries": [{"video_id": "ID", "title": "...", "url": "...",
 "duration": 120, "thumbnail": "..."}]}
```
Entries are extracted flat (fast); capped at 200. Watch URLs carrying `&list=`
are rewritten to the pure playlist URL. Mix/Radio (RD...) playlists are refused
by YouTube anonymously and surface a friendly error.

### POST /download   body {"url"} or {"urls": [...]} + shared fields
Shared fields: `selector`, `mode` ("video"|"audio"), `quality`, `title`,
`subtitle` (optional language code, video mode only; e.g. "en" - the track is
embedded into the mp4 as mov_text when ffmpeg is present, and an .srt/.vtt
sidecar file is additionally ALWAYS saved next to the video). v2.3: the
auto-caption fix means auto-generated tracks actually download too
(writeautomaticsub); finished job payloads expose the sidecar path as
`subtitle_file`.
Single-URL response (v1 compatible): `{"ok": true, "job_id": "a1b2c3d4e5f6"}`.
Batch response: `{"ok": true, "job_ids": ["...", "..."], "count": 2,
"job_id": "<first>"}` (max 50 URLs). Jobs run on a 6-slot worker pool -
excess jobs stay `queued` with a `queue_position`.

### GET /status/{job_id}
```json
{"ok": true, "job_id": "...", "state": "queued|downloading|processing|finished|error|cancelled",
 "progress": 42.5, "speed": "2.5MiB/s", "eta": "00:31",
 "downloaded_bytes": 123456, "total_bytes": 300000,
 "filename": "Video title [ID].mp4", "title": "...", "mode": "video", "quality": "720p",
 "filepath": "/home/user/Downloads/Video title [ID].mp4", "download_dir": "/home/user/Downloads",
 "error": null, "created_at": 1700000000.0, "finished_at": null,
 "url": "...", "selector": "...", "subtitle": null, "subtitle_file": null, "queue_position": null}
```
`url`/`selector`/`subtitle`/`mode`/`quality` let UIs re-submit a failed job
(Retry). `queue_position` is 1-based while waiting, else null. v2.2:
`filepath` is the full path of the finished file (null until `finished`) and
`download_dir` is the save folder it was written to. v2.3: `subtitle_file`
is the path of the saved subtitle sidecar next to the video (e.g.
"Title [ID].en.srt"), null when the job has none. v2.3: on cancel/failure
the server auto-deletes partial files (*.part/*.ytdl/*.tmp/.fNNN fragments
and zero-byte outputs), so no corrupted leftovers remain.

### POST /cancel   body {"job_id"}
`{"ok": true, "state": "cancelled|downloading"}` - queued jobs are cancelled
immediately; running jobs abort at the next progress tick. Unknown job => 404.
v2.3: the server also auto-deletes the job's partial files (*.part/*.ytdl/
*.tmp/.fNNN fragments, zero-byte outputs).

### GET /jobs
```json
{"ok": true, "jobs": [ ...same shape as /status, active first (oldest first),
 then the 20 most recent terminal jobs... ]}
```
The queue view: up to MAX_CONCURRENT_DOWNLOADS (6 since v2.5, was 3) jobs run in parallel.
v2.3: each job payload also carries `subtitle_file` exactly as in /status.

### POST /jobs/clear   (no body needed)
`{"ok": true, "cleared": 3}` - removes finished, error and cancelled jobs
from the queue view (GET /jobs); active and queued jobs are untouched and
history entries are kept. Failure: `{"ok": false, "error": "..."}`.

### GET /history
```json
{"ok": true, "items": [{"job_id", "title", "filename", "filepath", "size_mb", "mode", "quality",
 "state", "finished_at", "url", "selector", "subtitle", "subtitle_file", "error"}]}
```
Newest first, persisted to server/history.json, capped at 100. The v2 fields
power the Retry button. v2.2: `filepath` is the full path of the finished
file (null when unknown). v2.3: `subtitle_file` is the path of the saved
subtitle sidecar next to the video (null when there is none).

### POST /open-folder   (no body needed)
`{"ok": true}` - opens the current downloads dir (os.startfile / open / xdg-open).

### GET /settings
```json
{"ok": true, "download_dir": "/home/user/Downloads", "download_dir_custom": false,
 "version": "2.5.1", "yt_dlp": "2026.11.23", "ffmpeg": true,
 "ffmpeg_status": "ready", "ffmpeg_progress": null}
```
`download_dir` is where every download is saved; `download_dir_custom` is true
when the user configured a folder (persisted to server/settings.json), false
for the automatic default (~/Downloads, falling back to <server>/downloads).
v2.2: `ffmpeg_status`/`ffmpeg_progress` mirror the /health fields.

### POST /settings   body {"download_dir": "D:\\YouTube Downloads"}
Absolute path recommended; a relative path is resolved against the server
folder. An empty string resets to the automatic default. The folder is created
when missing and persisted to server/settings.json (used again on restart).
Success: `{"ok": true, "download_dir": "...", "download_dir_custom": true}`.
Failure (folder not creatable): `{"ok": false, "error": "..."}`.

## Extension message protocol (chrome.runtime.sendMessage, handled by background.js)

Requests:
- `{type: 'PING_SERVER'}` => `{ok: true, running: true, health: {...}}` | `{ok: false, running: false, error}`
- `{type: 'GET_VIDEO_INFO', url}` => `{ok: true, info: {video_id,title,channel,duration,thumbnail,ffmpeg,subtitles,formats,audio}}` | `{ok: false, error}`
- `{type: 'GET_VIDEO_INFO', url, playlist: true}` => `{ok: true, playlist: true, title, count, truncated, entries}` | `{ok: false, error}`
- `{type: 'START_DOWNLOAD', url, selector, mode, quality, title, subtitle?}` => `{ok: true, jobId}` | `{ok: false, error}`
- `{type: 'START_BATCH', urls: [...], selector, mode, quality, title, subtitle?}` => `{ok: true, jobIds: [...], count}` | `{ok: false, error}`
- `{type: 'GET_STATUS', jobId}` => `{ok: true, status: {...}}` | `{ok: false, error}`
- `{type: 'CANCEL_JOB', jobId}` => `{ok: true, state}` | `{ok: false, error}`
- `{type: 'CLEAR_JOBS'}` => `{ok: true, cleared: <int>}` | `{ok: false, error}`
- `{type: 'GET_JOBS'}` => `{ok: true, jobs: [...]}` | `{ok: false, error}`
- `{type: 'GET_HISTORY'}` => `{ok: true, items: [...]}`
- `{type: 'OPEN_FOLDER'}` => `{ok: true}` | `{ok: false, error}`
- `{type: 'GET_SERVER_SETTINGS'}` => `{ok: true, serverSettings: {download_dir, download_dir_custom, version, yt_dlp, ffmpeg, ffmpeg_status, ffmpeg_progress}}` | `{ok: false, error}`
- `{type: 'SAVE_SERVER_SETTINGS', downloadDir: 'D:\\YouTube Downloads'}` (empty string = reset) => `{ok: true, downloadDir, custom}` | `{ok: false, error}`
- `{type: 'GET_SETTINGS'}` => `{ok: true, settings: {defaultQuality: '720p', defaultMode: 'video', showPageButton: true, showQuickButton: true, notify: true, subtitleLang: ''}}`
- `{type: 'SAVE_SETTINGS', settings: {partial}}` => `{ok: true, settings: {merged}}`

Broadcasts (background -> all youtube tabs via chrome.tabs.sendMessage; one-way):
- `{type: 'JOB_UPDATE', jobId, state, progress, filename, title, error, queuePosition}`

Rules:
- All responses are async: background MUST `return true` from onMessage listener.
- Senders MUST tolerate `undefined` responses (service worker asleep/restarting)
  and retry with growing delays (content panel: 300/1000/2500 ms; popup and
  options: 300/1000 ms) before showing a background-unreachable error. The
  panel's error banner offers a one-click 'Reload page' action for the
  orphaned-content-script case (extension was reloaded).
- Settings stored in chrome.storage.sync under key `yqd_settings`; the download
  folder lives on the companion server (server/settings.json) and is edited via
  GET/SAVE_SERVER_SETTINGS. v2.3: `yqd_settings` carries TWO independent
  on-page button toggles - `showPageButton` (the 'Download video' panel FAB)
  and `showQuickButton` (the 'Quick download' bolt, boolean, default true) -
  both default to visible.
- Server base URL constant: `http://127.0.0.1:8765`. Fetch network failure maps to
  the "Companion app is not running" state. v2.4: UIs do NOT dead-end there - the
  popup and panel show a friendly setup card naming the OS-specific installer
  (INSTALL_WINDOWS.bat / INSTALL_MAC.command / INSTALL_LINUX.sh) with a
  "Check again" button, and both surfaces AUTO-RETRY while the server is down
  (popup every 5 s, panel every 6 s), recovering with a
  "Companion app is back online" toast the moment /health answers again
  (no page reload).

### Client state persistence (v2.2)

chrome.storage.session keys (session-scoped, cleared when the browser closes;
all access is wrapped in try/catch so Chrome builds without
chrome.storage.session degrade gracefully):

- `yqd_info_cache`: videoId -> {info, fetchedAt}, max 25 entries, TTL
  10 minutes - written by the service worker so GET_VIDEO_INFO answers
  instantly even after a service-worker restart.
- `yqd_jobs`: jobId -> record, used by the service worker.
- `yqd_batch_urls`: the popup's batch textarea content (saved debounced
  ~500 ms on input, restored when the popup reopens, cleared again after a
  successful batch start; the popup also stores its batch quality select
  under `yqd_popup_sel`).

onInstalled behaviour (v2.2): after an extension update/reload, open YouTube
tabs are reloaded automatically once so their orphaned content scripts pick
up the new background worker (fixes "Could not reach the extension background
worker").

## v2.4.0 lifecycle: one-time setup, autostart, watchdog, single-instance guard

- Manifest version: **2.5.1** (extension/manifest.json; aligned with
  SERVER_VERSION, which was also bumped to "2.5.1" in v2.5.1 - the v2.4.0
  mismatch between manifest and server is gone).
- One-click installers: `INSTALL_WINDOWS.bat` / `INSTALL_MAC.command` /
  `INSTALL_LINUX.sh` each run `python install.py`, which: checks Python >= 3.9
  (Windows: uses the bundled runtime instead - see the **v2.5.1 runtime
  contract** below), creates `.venv`, pip-installs flask + yt-dlp
  (server/requirements.txt, always via `python -m pip`),
  warns when ffmpeg is missing (auto-install still happens at server first
  start), REGISTERS AN OS AUTOSTART (unless `--no-autostart` is passed), then
  launches `server/companion_watchdog.py` immediately and verifies GET
  /health before printing "Setup complete".
- Autostart artifacts per OS:
  - Windows: Task Scheduler task **`YouTubeDownloaderCompanion`**, triggered
    at logon, running `.venv\Scripts\pythonw.exe` on
    `server/companion_watchdog.py`.
  - macOS: LaunchAgent label **`com.youtubeqdl.companion`**
    (`~/Library/LaunchAgents/com.youtubeqdl.companion.plist`, RunAtLoad +
    KeepAlive).
  - Linux: systemd user unit **`youtubeqdl-companion.service`**
    (Restart=always), plus fallback XDG autostart desktop entry
    **`youtubeqdl-companion.desktop`** in `~/.config/autostart/`.
- Uninstall: `UNINSTALL_WINDOWS.bat` / `UNINSTALL_MAC_LINUX.sh` /
  `python install.py --uninstall` remove the autostart artifacts only
  (`.venv`, settings, history and downloaded files are kept).
- `server/companion_watchdog.py` (NEW, stdlib-only): keep-alive loop probing
  `http://127.0.0.1:8765/health` every 10 s, restarting `server.py` when
  nothing answers; appends to **`server/watchdog.log`**, capped at ~200 KB.
  Limitation to state honestly: the watchdog cannot resume jobs - a download
  in flight when the server process dies is lost (retry from the queue once
  the app is back).
- Single-instance guard (server.py v2.4.0): at startup the server probes
  GET /health on 127.0.0.1:8765 first; if an instance already answers with
  `ok: true`, the new process prints "already running" and exits with code 0
  (no port-in-use crash). Double launches - autostart at login plus a manual
  `start_server.bat` / `start_server.sh` / `python server/server.py` - are
  therefore harmless.
- All REST shapes (/health, /formats, /download, /status, /cancel, /jobs,
  /jobs/clear, /history, /open-folder, /settings) are UNCHANGED in v2.4.0
  and again in v2.5.1; `version` strings in responses now read "2.5.1".

## v2.5.1 runtime contract: interpreter chain, pip, runtime/ layout, autostart idempotency, watchdog resolution

Implementations (install.py, the wrappers, companion_watchdog.py) MUST
follow exactly this contract:

- **Interpreter selection chain** (in priority order, evaluated at every
  launch attempt, not just install time):
  1. `runtime\python\pythonw.exe` (and `python.exe` for console use) - the
     bundled private runtime, extracted from `runtime/python-embed.zip`;
  2. `.venv\Scripts\pythonw.exe` (Windows) / `.venv/bin/python` (macOS/Linux)
     - used only after VALIDATION: the interpreter must actually run (a
     moved-folder venv cannot be trusted);
  3. system `python` / `python3` on PATH (macOS/Linux; on Windows this is a
     last resort because of the Microsoft Store "Python was not found"
     stub).
- **venv validation and auto-repair**: install.py VALIDATES the existing
  `.venv` (interpreter runs, pip works) instead of trusting its existence;
  a broken or moved venv is auto-deleted and recreated. No user action is
  required - this is the fix for the real-world "Fatal error in launcher"
  failure (venv launchers embed absolute paths; moving the folder breaks
  them).
- **pip invocation rule**: pip is ALWAYS invoked as `<python> -m pip`, never
  as `pip.exe` / `pip3` launchers (the launchers are exactly the files that
  embed stale absolute paths). Bootstrap on Windows uses the shipped
  `runtime/get-pip.py` via `python runtime/get-pip.py` when the embedded
  runtime has no pip yet.
- **runtime/ layout (shipped files MUST be kept in the package)**:
  - `runtime/python-embed.zip` - official Python 3.13 embeddable build
    (python.exe, pythonw.exe, python313.dll, stdlib);
  - `runtime/get-pip.py` - pip bootstrap for the embedded runtime;
  - `runtime/python/` - created by the installer on first install (extraction
    via PowerShell `Expand-Archive`, with `tar` as fallback); safe to delete,
    re-extracted on the next install run.
- **Autostart registration targets (unchanged names, idempotent since
  v2.5.1)**: Windows Task Scheduler task `YouTubeDownloaderCompanion`
  (logon trigger, running the RESOLVED interpreter on
  `server/companion_watchdog.py`), macOS LaunchAgent
  `com.youtubeqdl.companion`, Linux systemd user unit
  `youtubeqdl-companion.service` plus XDG fallback
  `~/.config/autostart/youtubeqdl-companion.desktop`. Re-running the
  installer OVERWRITES these with the CURRENT absolute paths (registration
  is safe to repeat any number of times); moving the project folder
  therefore heals by one more installer run.
- **Watchdog resolve order**: `server/companion_watchdog.py` resolves the
  interpreter for every (re)start attempt in the chain above
  (runtime -> validated venv -> system) and logs its choice to
  `server/watchdog.log`, so a deleted `runtime/python/` or a rebuilt
  `.venv` is picked up automatically on the next restart.

## File ownership (agents must NOT touch files outside their list)

- Task 2-a: extension/background.js, extension/content.js, extension/content.css
- Task 2-b: extension/popup.html, extension/popup.css, extension/popup.js,
            extension/options.html, extension/options.css, extension/options.js
- Task 2-c: server/server.py, server/requirements.txt
- Task 2-d: README.md, install.py, start_server.sh, start_server.bat,
            extension/icons/icon{16,32,48,128}.png, tests/test_server.py
- manifest.json already written by the coordinator - DO NOT modify.
