# 🎬 YouTube Quality Downloader

[![Latest release](https://img.shields.io/github/v/release/simpletarun/Videos-Downloder?color=%23e53935&style=for-the-badge)](https://github.com/simpletarun/Videos-Downloder/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-2979ff?style=for-the-badge)](LICENSE)
[![Windows · macOS · Linux](https://img.shields.io/badge/Windows%20%7C%20macOS%20%7C%20Linux-2e7d32?style=for-the-badge)](#one-time-setup-2-minutes)
[![100% local](https://img.shields.io/badge/100%25%20local%20%7C%20no%20telemetry-ef6c00?style=for-the-badge)](#important-why-a-companion-app-is-required)

> **Pick your quality — up to 4K (2160p) or MP3 320 kbps — and download YouTube videos, Shorts and playlists straight to your PC.**
> A red button appears right on the watch page. Powered by [yt-dlp](https://github.com/yt-dlp/yt-dlp) running locally on your machine.

---

## ⚡ Quick start

| | Step | What to do |
| --- | --- | --- |
| **1** | **Get it** | Download the ready-to-run ZIP from **[Releases → Latest](https://github.com/simpletarun/Videos-Downloder/releases/latest)** and unzip it anywhere |
| **2** | **Install once** | Double-click **`INSTALL_WINDOWS.bat`** / **`INSTALL_MAC.command`** / **`INSTALL_LINUX.sh`** — Windows needs **no Python** (bundled runtime included), and autostart is registered for you |
| **3** | **Load Chrome extension** | `chrome://extensions` → enable **Developer mode** → **Load unpacked** → select the `extension/` folder |
| **4** | **Download** | Open a YouTube video → click the **🔴 red arrow** for the quality picker, or the **⚡ amber bolt** for one-click download |

That's it. The companion app starts automatically with your PC and heals itself — you never need to run a server manually.

## ✨ Highlights

| | |
| --- | --- |
| 🎯 **Every quality** — 2160p → 144p with real file sizes, plus MP3 128/192/320, WAV, Opus, M4A or original audio | ⚡ **One-click quick download** at your default quality |
| 📝 **Subtitles** — pick a language; embedded into MP4 + `.srt`/`.vtt` sidecar for VLC | 📂 **Fixed download folder** — set any path in Options |
| 📑 **Playlists & batches** — queue a whole playlist or paste up to 50 links at once | 🚀 **6 parallel downloads** with live progress, speed & ETA |
| 🔁 **Queue control** — Cancel, Retry and Clear; partial files auto-deleted on failure | 🛡️ **Self-healing** — autostart + watchdog + auto-reconnecting UI |
| 🔔 **Desktop notifications** + local download history (last 100 jobs) | 🪟 **Zero-setup Windows** — private Python runtime bundled in the ZIP |

## 🏗️ How it works

```
+--------------------------- Chrome ----------------------------------+
|                                                                     |
|  popup.html  +  content.js (floating button on watch pages)         |
|                          |                                          |
|          chrome.runtime.sendMessage                                 |
|                          v                                          |
|  background.js (MV3 service worker)                                 |
|                          |                                          |
|          fetch  ->  http://127.0.0.1:8765                           |
+--------------------------|------------------------------------------+
                           v
+---------------------- Companion app (Python) -----------------------+
|  Flask server (binds 127.0.0.1 only)                                |
|      |                                                              |
|      v                                                              |
|  yt-dlp  ->  ~/Downloads/Title [video-id].mp4                       |
+---------------------------------------------------------------------+
```

## IMPORTANT: why a companion app is required

Browsers cannot write raw YouTube DASH media streams to disk from a page
context, and the Chrome Web Store prohibits downloader extensions, so this
project ships as a side-loaded ("unpacked") extension paired with a small
local server that does the heavy lifting with yt-dlp. Nothing is uploaded
anywhere: the server binds to `127.0.0.1` only, talks exclusively to YouTube
for the video data, and writes files straight into your Downloads folder.

## Features

**What is new in v2.5.1:**

- **Bundled Windows Python runtime** - the package ships its own private
  Python (`runtime/python-embed.zip`, extracted to `runtime/python/` by the
  installer). Windows no longer needs Python installed at all; the Microsoft
  Store "Python was not found" stub can never break the install again.
- **Self-repairing installer** - `install.py` now validates the existing
  `.venv` instead of trusting that it exists: a broken or moved venv (the
  cause of the real-world "Fatal error in launcher" failure after moving
  the project folder) is automatically deleted and recreated. No manual
  steps.
- **`python -m pip` everywhere** - pip is never invoked through `pip.exe`
  launchers, which are the exact files that embed stale absolute paths
  inside a venv.
- **Idempotent autostart re-registration** - moved the folder? Run the
  installer once and the OS autostart entry is re-registered with the new
  path (and the watchdog re-resolves the interpreter on every restart).

**What is new in v2.4.0:**

- **One-time setup + autostart** - new double-click installers
  (`INSTALL_WINDOWS.bat`, `INSTALL_MAC.command`, `INSTALL_LINUX.sh`) install
  everything and register an OS autostart entry, so the companion app starts
  automatically at every login and self-heals. No more .bat files to start
  the server.
- **Companion watchdog** (`server/companion_watchdog.py`) - a keep-alive loop
  that checks the server every 10 s and restarts it if it ever dies; its log
  lives in `server/watchdog.log`
- **Single-instance guard** - starting the server twice is harmless: the
  second instance detects the running one and exits quietly
- **Auto-recovering UI** - when the companion app is off, the popup and the
  panel show a friendly setup card and auto-retry (popup every 5 s, panel
  every 6 s); a "Companion app is back online" toast appears the moment the
  server returns - no page reload
- **Cancelled-row retry in the popup** - cancelled queue rows now offer a
  Retry button, just like failed ones

- Quality picker from 2160p down to 144p (as offered by each video)
- **Real file sizes** - every quality row shows MB/GB (exact when YouTube
  provides them, otherwise a bitrate × duration estimate marked "≈")
- **Fixed download folder** - set any folder (e.g. `D:\YouTube Downloads`) on
  the options page; it is remembered across restarts
- **Automatic FFmpeg install (v2.2)** - on first start the server downloads a
  static ffmpeg build into `server/bin/`; progress shows in the popup and the
  server banner
- **State restore (v2.2)** - reopening the popup or panel shows the last
  video's qualities instantly; batch links survive tab switches
- Audio downloads: **MP3 128/192/320 kbps, WAV, Opus, M4A** or original format
  (sizes shown for the *output* format, so MP3 320 > 192 > 128)
- **Shorts supported** - the button and popup work on `/shorts/<id>` pages too
- **Subtitles** - pick a language in the panel; embedded into the MP4 (mov_text
  with ffmpeg). Auto-generated (ASR) caption tracks download too (v2.3 fix),
  and an .srt/.vtt sidecar file is always saved next to the video so players
  like VLC auto-load it
- **Playlists** - the panel detects `?list=` pages and can queue every video
- **Batch URLs** - paste up to 50 links into the popup, download all at once
- **6 parallel downloads** (v2.5, was 3) - a worker pool with a visible queue and positions
- **Cancel, Retry and Clear** - cancel any queued/running job, retry failed
  ones (cancelled rows get a Retry button in the popup since v2.4), and clear
  finished/failed/cancelled rows with one click (v2.3);
  partial files are auto-deleted on cancel or failure, so no corrupted
  leftovers ever remain in the downloads folder
- **Scrollable lists (v2.3)** - the popup's Download queue and Recent
  downloads scroll after about five rows instead of stretching the popup
- **One-click quick download** - the amber bolt button downloads at your
  default quality immediately, no panel needed
- **Separate on-page button toggles (v2.3)** - show/hide the 'Download video'
  panel button and the 'Quick download' bolt independently on the options page
- Live progress with speed and ETA while a job runs
- **Fast info lookups** - android/ios player client tried first (no JS
  challenge), per-video client caching, 10-minute response cache and a
  fail-fast retry profile
- Self-healing background connection: messages retry across service-worker
  restarts, open YouTube tabs reload themselves once after an extension update
  (v2.2), and the panel offers a one-click "Reload page" button as a last
  resort
- yt-dlp update check against the latest PyPI release (server banner + options)
- Premium dark-glass panel: thumbnail header, quality search filter, meta line
- Download history (last 100 jobs, persisted locally)
- Desktop notifications when a download finishes or fails
- Works both from the floating on-page button on watch/Shorts pages and
  from the extension toolbar popup
- 100% local: no accounts, no telemetry, no third-party services

## One-time setup (2 minutes)

You need Chrome 110+ and, on macOS/Linux, Python 3.9+ (see the
requirements table below). On Windows you need nothing but the package
itself. This is done ONCE - afterwards the companion app starts
automatically with your PC and keeps itself alive; you never need to open
a server file again.

**Windows quick start:** double-click `INSTALL_WINDOWS.bat` - that's all.
No Python installation needed: the package bundles its own private Python
runtime (extracted to `runtime/python/` during install). The companion
starts automatically at every login.

**Step 1 - macOS/Linux only: install Python** from
https://www.python.org/downloads/ (3.9 or newer).

**Step 2 - Unzip** the project folder anywhere you like.

**Step 3 - Double-click the installer for your OS (once):**

| OS | Double-click this file |
| --- | --- |
| Windows | `INSTALL_WINDOWS.bat` |
| macOS | `INSTALL_MAC.command` |
| Linux | `INSTALL_LINUX.sh` |

(macOS may block the first run of a `.command` file that came from an
unzipped download - right-click it once and choose **Open**.)

It runs `install.py`, which does the following (about a minute, needs
internet once for the pip packages):

- **Resolves a Python interpreter** in this order: the bundled Windows
  runtime (`runtime\python\python.exe`, extracted from
  `runtime/python-embed.zip` by the installer itself) -> your existing
  `.venv` (after validating that it actually works) -> a system Python 3.9+
  (macOS/Linux). All pip work is done with `python -m pip`, never `pip.exe`.
- **Creates or REPAIRS `.venv`** and pip-installs flask + yt-dlp into it; a
  broken or moved venv is auto-deleted and recreated. It also warns you
  when ffmpeg is missing (the server auto-installs ffmpeg on first start -
  see below)
- **Registers an OS autostart entry**: Windows creates the Task Scheduler
  task `YouTubeDownloaderCompanion` (runs at logon via the resolved
  interpreter: the bundled `runtime\python\pythonw.exe` or
  `.venv\Scripts\pythonw.exe`), macOS installs the LaunchAgent
  `com.youtubeqdl.companion` (RunAtLoad + KeepAlive), Linux installs the
  systemd user service `youtubeqdl-companion.service` (Restart=always) with
  an XDG autostart fallback
  (`~/.config/autostart/youtubeqdl-companion.desktop`)
- **Launches the companion watchdog** (`server/companion_watchdog.py`),
  which starts the server now and keeps it alive from now on
- **Verifies** `http://127.0.0.1:8765/health` and prints **Setup complete**

Do not want the autostart entry? Run `install.py --no-autostart` instead
(on Windows use `runtime\python\python.exe install.py --no-autostart`; on
macOS/Linux `python3 install.py --no-autostart`) - it skips registration
and you start the server manually (see **Manual start** below).

**Step 4 - Load the extension in Chrome:**

1. Open `chrome://extensions`
2. Enable **Developer mode** (toggle in the top-right corner)
3. Click **Load unpacked** and select the `extension` folder
4. Pin the extension to the toolbar (puzzle-piece icon)

**Step 5 - Done.** The companion app now starts automatically with your PC.
You never need to open a server file again.

## Everyday use

Open YouTube and use the buttons - there is nothing to start. The companion
app is already running in the background (started by the autostart entry
from Step 3 and kept alive by the watchdog).

If the popup or panel ever says **"Companion app is not running"** (for
example in the seconds right after login, while the app is still waking up),
do nothing: both surfaces auto-retry on their own - the popup re-checks
every 5 seconds, the panel every 6 - and a **"Companion app is back
online"** toast appears the moment the server answers again. No page reload
needed. While the app is off, the popup also shows a friendly setup card
naming the INSTALL file for your OS with a **Check again** button, in case
the companion app was never installed on this machine.

## Manual start (advanced/fallback)

Autostart + watchdog make manual starts unnecessary, but the old flow still
works - for example when you want to watch the server's live console output
(yt-dlp progress, cookie/client log lines) in a visible terminal:

- Windows: double-click `start_server.bat`, or run `python server/server.py`
- macOS/Linux: `./start_server.sh`
- `python install.py --start` still installs and launches in one go

This is safe to do alongside the autostart: since v2.4.0 the server has a
**single-instance guard** - if an instance already answers
`http://127.0.0.1:8765/health` with `ok: true`, the second instance prints
"already running" and exits quietly instead of crashing on a busy port.
Stop a manually started server with Ctrl+C as before; if the watchdog is
installed it will notice within 10 s and bring the app back.

## Usage

**From a YouTube watch or Shorts page:** two buttons appear near the player
(on `/watch?v=...` and `/shorts/<id>` pages):

- **Amber bolt (quick download)** - one click fetches the qualities and
  immediately starts the download at your default quality and mode.
- **Red arrow (panel)** - opens the quality panel: video thumbnail header,
  a filter box to search qualities (type "1080" or "mp3"), the full quality
  list with sizes, a subtitle language picker, the playlist section when the
  page is part of a playlist, and the server-wide download queue with
  cancel/retry (v2.3: the panel shows the same global queue as the popup,
  plus a Clear button for finished rows).

Click the quality you want (for example `1080p`, `MP3 320kbps`) and the
download starts. Progress is shown right in the button.

**From the popup:** click the extension icon while on a YouTube video page,
review the video title, channel, duration, and available qualities, and pick
one. The popup also shows the live download queue (all jobs, with cancel and
retry buttons and a **Clear** button that wipes finished/cancelled rows in
one click), a **Download multiple links** box (paste URLs, one per line,
max 50), recent downloads, and a button to open the downloads folder. Both
the queue and the recent list scroll after about five rows (v2.3), so the
popup stays compact no matter how much is queued.

**Playlists:** open any video that is part of a playlist - the panel shows a
"Playlist: ... (N videos)" card with a **Download all videos** button that
queues every entry at your default quality (up to 200 videos; 3 download at
a time).

**Subtitles:** pick a language in the panel's Subtitles dropdown (or set a
default in the options page). Video downloads then carry that track: with
ffmpeg it is embedded into the MP4 as mov_text, and an `.srt`/`.vtt` sidecar
file is additionally always saved next to the video, so players like VLC
auto-load it. Since v2.3 auto-generated (ASR) caption tracks download too
(the server enables yt-dlp's `writeautomaticsub`), so "auto" entries in the
picker produce real subtitle files instead of failing silently.

**On-page buttons:** the options page has separate toggles for the two
buttons near the player - "Show the 'Download video' button on video pages"
(the red arrow that opens the panel) and "Show the 'Quick download' button
on video pages" (the amber bolt). Both are visible by default; since v2.3
they can be hidden independently (the `showPageButton` / `showQuickButton`
settings).

**Download folder:** by default everything lands in your user's Downloads
folder. To use a fixed folder instead (for example `D:\YouTube Downloads`),
open the extension **options page**, type the path into **Download folder**,
and click **Save settings**. The setting is pushed to the companion server
(POST /settings) and kept across server restarts (stored in
`server/settings.json`); the folder is created when missing. **Open folder**
opens it in your file manager, and the folder is also shown by the
"Test server connection" result and as "Saving to: ..." in the popup and
panel footers.

**Quality buttons:** each button maps to a yt-dlp format selector
(`bestvideo[height<=H]+bestaudio`, falling back to progressive-only `best[H]`
when ffmpeg is missing). Unavailable qualities are simply not shown for a
given video.

**Where files land:** in your download folder (default: your user's Downloads
folder - see **Download folder** above to change it), named
`Title [video-id].mp4` (for example `My Video [dQw4w9WgXcQ].mp4`), so they
never collide and stay easy to trace back to the source video. Finished
download rows show "Saved to <full path>".

## Requirements

| Component | Required | Notes |
| --- | --- | --- |
| Chrome | 110+ | Manifest V3 service worker support |
| Python (Windows) | none needed | the bundled private runtime in `runtime/` is used |
| Python (macOS/Linux) | 3.9+ | 3.12 tested |
| yt-dlp / Flask | installed by the INSTALL_* installers (`install.py`) | via `server/requirements.txt` |
| ffmpeg | optional | auto-installed by the server on first start (v2.2, see below); **required** for 1080p+ (stream merging) and MP3 conversion; without it only lower-quality progressive downloads work |
| Internet | yes | to youtube.com only, from your machine |

## Automatic FFmpeg install (v2.2)

ffmpeg is what makes 4K/1440p/1080p and MP3 possible: YouTube serves those
qualities as separate video and audio streams that must be merged into one
file, and MP3 requires re-encoding the audio. Since v2.2 the companion server
installs it for you:

- On first start, when ffmpeg is not found on your PATH, the server downloads
  a static ffmpeg build into `server/bin/` and uses it from then on: Windows
  fetches the gyan.dev release-essentials zip, Linux the BtbN FFmpeg-Builds
  linux64 tar.xz, macOS the evermeet.cx static build.
- Progress is visible in two places: the server startup banner prints the
  percentage, and the extension popup shows "FFmpeg installing (X%)...".
- When the install finishes, the higher qualities and MP3 options appear
  (reopen a video to refresh the list). The build is kept in `server/bin/`,
  so it is downloaded only once.

Opt out by setting the environment variable `YQD_AUTO_FFMPEG=0` before
starting the server - the popup then shows "FFmpeg not installed
(auto-install disabled)" and only progressive qualities (up to 720p) and no
MP3 conversion are available.

Manual install alternative: put ffmpeg on the PATH yourself - download from
https://ffmpeg.org, run `winget install ffmpeg` or `choco install ffmpeg`
(Windows), `brew install ffmpeg` (macOS) or `sudo apt install ffmpeg`
(Linux) - and restart the server; it is auto-detected at startup. If the
automatic download fails (no internet, blocked download), the popup shows
"FFmpeg auto-install failed - see README" and one of the manual options
above is the way forward.

## Automatic reconnection (v2.2)

After you update or reload the extension, previously opened YouTube tabs kept
the old, now orphaned copy of the page script - which is what produced
"Could not reach the extension background worker". Since v2.2 the extension
heals this on its own: right after an update/reload, open YouTube tabs are
reloaded automatically (once) so the fresh content script is injected and
downloads keep working without any action from you. The panel also reloads
the page by itself when it detects the stale state; the one-click
**Reload page** button remains as a last resort.

## State restore (v2.2)

Reopening the popup or the panel now shows the last video's quality list
instantly instead of "Loading video info...": fetched info is cached per
video in `chrome.storage.session` (10-minute TTL), so the caches survive
service-worker restarts. The popup also keeps what you typed into the
**Download multiple links** box and the selected batch quality, so switching
tabs (which closes the popup) and coming back restores the exact same text.

## Queue cleanup, subtitle sidecars and partial files (v2.3)

**Clear finished downloads:** the Download queue header in the popup (and
the same header in the on-page panel) has a **Clear** button. It appears
whenever at least one row is finished, failed or cancelled and sends
`POST /jobs/clear` to the companion server, which removes those rows from
the queue view (`{"ok": true, "cleared": <N>}`) while leaving running and
queued jobs untouched - so the queue no longer fills up with "Cancelled"
rows.

**No corrupted leftovers:** when a job is cancelled or fails, the server
auto-deletes its partial files (`.part`, `.ytdl`, `.tmp` and `.fNNN` stream
fragments) and zero-byte outputs, so the download folder never keeps
unplayable half-written files.

**Subtitle sidecars:** the server's auto-caption fix (v2.3) means
auto-generated subtitle tracks are actually downloaded now
(`writeautomaticsub`), embedded via mov_text when FFmpeg is present, and an
`.srt`/`.vtt` sidecar is ALWAYS saved next to the video (VLC auto-loads it).
Job payloads may include `subtitle_file` - the path of the saved sidecar
(null when the job has none).

## Where to see the save path

- Panel footer: "Saving to: <folder>".
- Finished download rows: "Saved to <full path>".
- Popup footer: "Saving to: <folder>" above the Open folder button.
- Options page: the "Test server connection" line ends with
  "saves to <folder>".
- API: `GET /status/<job_id>` returns `filepath` (full path of the finished
  file) and `download_dir`.

## Troubleshooting

**"Could not reach the extension background worker"** - the panel could not
talk to the extension's service worker. This happens right after the
extension was reloaded/updated (old open tabs keep a stale copy of the page
script). Since v2.2 the extension fixes this itself: open YouTube tabs are
reloaded automatically once (see **Automatic reconnection** above). If the
banner still cannot connect it retries several times and shows a
**Reload page** button - click it and the panel works immediately. If it keeps
appearing, also reload the extension at `chrome://extensions`.

**"size n/a" in the quality list** - sizes are estimated from
the stream bitrate × video duration when YouTube omits exact file sizes (the
popup shows "≈" for estimates). Only live streams (no known duration) can
still show "size n/a". Audio sizes are estimated for the converted output,
so MP3 320kbps > 192kbps > 128kbps.

**The popup/panel says the companion app is not running** - the extension
cannot reach `http://127.0.0.1:8765`. First wait about 10 seconds: the
popup auto-retries every 5 s and the panel every 6 s, so a companion app
that is still waking up (e.g. right after login) recovers by itself with a
"Companion app is back online" toast. Still offline? Double-click the
INSTALL file for your OS again (`INSTALL_WINDOWS.bat` / `INSTALL_MAC.command`
/ `INSTALL_LINUX.sh`) - re-running it is safe, the server's single-instance
guard stops duplicates. Check `server/watchdog.log`: the watchdog appends a
line every time it (re)starts the server (log capped at ~200 KB). The
server's own log lines (extraction client info, cookies, errors) appear in
its console window, which you only see with a manual start. If the watchdog
log shows nothing at all, the autostart entry is probably missing (never
installed or removed): re-run the installer, or start the server manually
(see **Manual start** above).

**"Fatal error in launcher" (after moving the project folder)** - a venv's
`pip.exe`-style launchers embed the original absolute path of the install,
so moving the folder breaks them and the companion app dies with
"Fatal error in launcher: Unable to create process". Since v2.5.1 this
repairs itself: run `INSTALL_WINDOWS.bat` once from the folder's NEW
location and the installer validates the venv, automatically deletes and
recreates it when broken (or uses the bundled runtime), and re-registers
the autostart entry with the new path. You do not need to delete `.venv`
manually or reinstall anything. After moving the folder, always re-run the
installer once so the login autostart points to the new path.

**"Python was not found" (Microsoft Store stub)** - with v2.5.1 this can no
longer affect the companion app on Windows: the package brings its own
interpreter, so no system Python is needed. For reference, the app resolves
its interpreter in this order: the bundled `runtime\python\pythonw.exe` ->
the validated `.venv\Scripts\pythonw.exe` -> a system `python`. If you type
`python` in a terminal and see that message, it is Windows' Microsoft Store
placeholder talking - it only means no system Python is installed; the
downloader works anyway. To run a Python command yourself on Windows, use
`runtime\python\python.exe`.

**How do I stop it running automatically?** - double-click
`UNINSTALL_WINDOWS.bat` (Windows) or run `./UNINSTALL_MAC_LINUX.sh`
(macOS/Linux); from a terminal, `python install.py --uninstall` does the
same on every OS. Only the autostart entry is removed - your `.venv`,
settings, history and downloaded files are kept. Start the server manually
afterwards (see **Manual start** above), or re-run the INSTALL file to turn
autostart back on.

**A download was interrupted when the PC shut down (or the server was
killed)** - in-flight jobs cannot resume: the watchdog brings the companion
app back after an unclean exit, but a job that was mid-download when the
process died is lost (it shows as failed, or disappears, after the
restart). Partial files are cleaned up automatically, so just click
**Retry** on the affected queue rows or re-submit the batch list. Finished
downloads and history are not affected.

**"ffmpeg missing" warning** - since v2.2 the server installs ffmpeg
automatically on first start (see **Automatic FFmpeg install** above); watch
the "FFmpeg installing (X%)..." hint in the popup or the percentage in the
server banner. To install it manually instead: Windows `winget install ffmpeg`
or https://ffmpeg.org; macOS `brew install ffmpeg`; Linux
`sudo apt install ffmpeg` - then restart the server; it is auto-detected at
startup. Without it, only lower-quality progressive streams and no MP3
conversion are available.

**1080p is not offered** - YouTube serves 1080p and above as separate video
and audio streams (DASH), which require ffmpeg to merge (auto-installed by
the server since v2.2 - see **Automatic FFmpeg install**). Without ffmpeg the
extension only shows progressive qualities (usually up to 720p). If ffmpeg is
installed and it still is not offered, that specific video simply does not
have that quality available.

**Port 8765 already in use** - another process is listening on the port. Stop
that process, or change the `PORT` constant in `server/server.py` and the
`host_permissions` entry in `extension/manifest.json` to match, then restart
the server and reload the extension.

**"YouTube asked for sign-in verification (bot check)"** - YouTube sometimes
blocks anonymous downloads from certain IPs (VPNs, datacenters, cloud machines)
and asks the client to sign in. The fix is to give the downloader your browser
cookies:

1. Install a cookie-export extension in Chrome (e.g. "Get cookies.txt
   LOCALLY"), open youtube.com while logged in, and export cookies in
   Netscape format.
2. Save the file as `server/cookies.txt` (next to `server.py`).
3. Restart the companion server - the log line `Using cookies file:` confirms
   it was picked up. The file is used automatically for every request.

Anonymous access keeps working whenever your IP is not flagged, so only create
the file if you actually hit this error.

**"This video is not available" (but it plays in your browser)** - YouTube
serves some videos only to specific player clients, and yt-dlp's default
clients get refused even though the video is fine. The companion server now
handles this automatically: it retries the video through a chain of player
clients (android/ios -> default -> web_safari/web -> web_embedded/mweb/tv ->
android_vr) and remembers which client worked for each video, so later
requests start directly with the winning client. If a client answers with an
unusually small format list (only ~360p), the server keeps looking instead of
trusting it, so 4K/1080p never silently disappear. The server log shows
`Extraction succeeded with player client(s): ...` when a fallback was needed.
If even that fails, the error explains the remaining options:

1. **Update yt-dlp** - run `update_ytdlp.bat` (Windows) or
   `./update_ytdlp.sh` (macOS/Linux), then restart the server. YouTube
   changes its internals constantly and old yt-dlp versions break first.
2. **Add cookies** - age-restricted and members-only videos need your login:
   export cookies to `server/cookies.txt` (see the bot-check section above).
3. **Install a JavaScript runtime** - install Deno (https://deno.com, the
   easiest option) or use an existing Node.js/Bun installation. Current
   yt-dlp versions need a JS runtime to solve YouTube's player challenges;
   without one, extraction is slower and some qualities may be missing
   (videos may show only one or two quality options). The server enables the
   detected runtime automatically and the startup banner shows
   `JS runtime : found (...)` - restart the server after installing.

Truly private, deleted, or region-locked videos cannot be downloaded by any
client - the final error message tells you when this is the likely cause.

**"Loading video info..." speed** - every lookup starts with the
android/ios player clients (the fastest, no JavaScript challenge) and caches
both the winning client and the full response per video for 10 minutes
(v2.2: the cache now lives in chrome.storage.session and survives
service-worker restarts), so the first open is usually a single fast request
and re-opening a video is instant (even after the background worker
restarted). If the first fetch for
a video is still slow on your connection:

1. **Install Deno** (https://deno.com) or have Node.js available - the
   server enables it automatically and yt-dlp stops wasting attempts on
   clients it cannot fully use. This also unlocks more quality options.
2. The server uses a fail-fast retry profile for info lookups, so a rejected
   video reports back in seconds instead of after three full retry rounds.

**`getaddrinfo failed` / `[Errno 11001]` in the server log** - Windows could
not resolve `youtube.com` at that moment: your internet connection dropped,
or your DNS server did. yt-dlp already retries, so a single transient error
is harmless; if it repeats, check your internet or switch DNS (e.g. to
1.1.1.1 / 8.8.8.8). The extension shows the friendly "check your network"
message in that case.

**"YouTube would not share this playlist"** - the link is a Mix/Radio stream
(`youtube.com/playlist?list=RD...`). YouTube generates those per session and
does not allow anonymous extraction of them - only regular playlists
(`list=PL...`) can be downloaded.

**Cancel a download** - every queue row (panel and popup) has a Cancel
button. Queued jobs stop instantly; running jobs abort within a second or
two (at the next progress tick). Cancelled jobs are marked "Cancelled" in the
history, and failed jobs - plus, since v2.4, cancelled rows in the popup -
offer a Retry button that re-submits the exact original request. Since v2.3
cancel/failure also auto-deletes partial files (no corrupted leftovers), and
the **Clear** button in the queue header removes finished/cancelled rows at
once (POST /jobs/clear).

**Corporate proxy / firewall** - the extension only talks to
`127.0.0.1:8765`, so proxies rarely matter for it, but the Python server must
be able to reach `youtube.com`. Configure proxy environment variables
(`HTTP_PROXY` / `HTTPS_PROXY`) for the terminal that runs the server if your
network requires it. For the autostart/watchdog-launched server (no terminal
window), define them as user environment variables so the watchdog-spawned
server inherits them.

**Changed extension code has no effect** - unpacked extensions do not
auto-reload. Open `chrome://extensions`, click the reload (circular arrow)
icon on the extension card, and refresh the YouTube tab.

## FAQ

**Is this allowed?** Downloading YouTube videos is a gray area. This project
is intended for personal archival use of content you own or that is licensed
for reuse, and for situations where downloading is permitted by law and by
the rights holder. Please respect copyright and YouTube's Terms of Service
(see the Legal section below). The project performs no DRM circumvention:
yt-dlp does not break any encryption, it fetches streams that YouTube serves
to your browser anyway.

**Does it work for playlists?** Yes - the on-page panel detects `?list=`
pages and can queue every video in the playlist (up to 200 entries, 3
downloading at a time). Mix/Radio playlists (`list=RD...`) are refused by
YouTube anonymously. The extension itself activates on watch pages
(`/watch?v=...`) and Shorts pages (`/shorts/<id>`).

**What about privacy?** Everything runs locally on your machine. There is no
telemetry, no analytics, no account, and no upload. The extension talks only
to `youtube.com` (to detect the current video) and to `127.0.0.1:8765` (your
own companion server). The server talks only to YouTube. Download history is
kept in a local JSON file on your disk.

## Legal and ethical use

This software is provided for **educational purposes** and for **personal,
non-infringing use**: archiving content you own, content licensed under
Creative Commons or similar reuse-friendly licenses, or any case in which
downloading is explicitly permitted by law and by the rights holder.

You, the user, are responsible for complying with YouTube's Terms of Service
and with the copyright law of your jurisdiction. Do not use this project to
redistribute copyrighted material or to circumvent any technical protection
measure. The authors of this project accept no liability for misuse.

## Project structure

```
youtube-quality-downloader/
|-- extension/              # Chrome MV3 extension (load this folder unpacked)
|   |-- manifest.json
|   |-- background.js       # service worker: messaging + server API calls
|   |-- content.js/.css     # floating download button on watch pages
|   |-- popup.html/.js/.css # toolbar popup UI
|   |-- options.html/.js/.css
|   `-- icons/              # icon16/32/48/128.png
|-- server/                 # local companion app
|   |-- server.py           # Flask API on 127.0.0.1:8765 (v2.4: single-instance guard)
|   |-- companion_watchdog.py  # keep-alive loop (v2.4): restarts server.py when /health is down
|   |-- watchdog.log        # watchdog log (created on first run, capped at ~200 KB)
|   |-- bin/                # auto-installed static ffmpeg (v2.2, created on first start)
|   `-- requirements.txt    # flask, yt-dlp
|-- tests/
|   `-- test_server.py      # offline unit tests (stubbed yt-dlp)
|-- runtime/                # bundled private Python runtime (Windows installs)
|   |-- python-embed.zip    # official embeddable Python - must stay in the folder
|   |-- get-pip.py          # bootstraps pip into the embedded runtime
|   `-- python/             # extracted by the installer on first install (safe to delete)
|-- install.py              # installer + autostart registration (v2.4; --no-autostart / --uninstall)
|-- INSTALL_WINDOWS.bat     # one-click installer (Windows)
|-- INSTALL_MAC.command     # one-click installer (macOS)
|-- INSTALL_LINUX.sh        # one-click installer (Linux)
|-- UNINSTALL_WINDOWS.bat   # removes the autostart task (Windows)
|-- UNINSTALL_MAC_LINUX.sh  # removes the autostart entries (macOS/Linux)
|-- start_server.sh         # manual launcher (macOS/Linux, fallback)
|-- start_server.bat        # manual launcher (Windows, fallback)
|-- update_ytdlp.sh         # yt-dlp updater (macOS/Linux)
|-- update_ytdlp.bat        # yt-dlp updater (Windows)
`-- README.md
```

**About `runtime/` (Windows):** `runtime/python-embed.zip` and
`runtime/get-pip.py` are shipped with the package and MUST stay in the
folder when you copy or move it. `runtime/python/` is created by the
installer on first install and is safe to delete - it is re-extracted from
the zip on the next install run. Since v2.5.1 no system Python is needed
on Windows at all.

## Credits

Built on the shoulders of giants:

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) - the download engine
- [Flask](https://flask.palletsprojects.com/) - the local REST API
- Chrome [Manifest V3](https://developer.chrome.com/docs/extensions/mv3/) -
  extension platform
