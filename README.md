# 🎬 Universal Video Downloader

[![Latest release](https://img.shields.io/github/v/release/simpletarun/Videos-Downloder?color=%23e53935&style=for-the-badge)](https://github.com/simpletarun/Videos-Downloder/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-2979ff?style=for-the-badge)](LICENSE)
[![100% local](https://img.shields.io/badge/100%25%20local%20%7C%20no%20telemetry-ef6c00?style=for-the-badge)](#legal--privacy)

Chrome extension (Manifest V3) + a small local Python companion app powered by [yt-dlp](https://github.com/yt-dlp/yt-dlp). Download videos from **YouTube and any other website** in the quality you choose — straight to your PC. No accounts, no telemetry, no cloud.

> Formerly "YouTube Quality Downloader" (renamed in v2.6.1).

## ⚡ Quick start

1. Download [`universal-video-downloader-v2.9.0.zip`](https://github.com/simpletarun/Videos-Downloder/releases/latest) and unzip it anywhere.
2. Double-click the installer once: **`INSTALL_WINDOWS.bat`** / **`INSTALL_MAC.command`** / **`INSTALL_LINUX.sh`**. Windows needs **no Python** (private runtime bundled). Autostart + watchdog are set up for you.
3. In Chrome: `chrome://extensions` → **Developer mode** → **Load unpacked** → select `extension/`.
4. Open a video → click the **red button** (YouTube) or **Download pill** (other sites), or use the toolbar popup.

## ✨ Features

- **Any website + YouTube** — visible `<video>` elements get a Download pill; YouTube watch/Shorts pages get a quality panel
- **2160p → 144p** with real file sizes, plus **MP3 128/192/320**, WAV, Opus, M4A or original audio
- **Subtitles** embedded in MP4 + `.srt`/`.vtt` sidecar; **playlists** and **batch URLs** (up to 50 links)
- **6 parallel downloads** with live progress/ETA, cancel, retry, clear, history and desktop notifications
- **Fixed download folder** (Options), auto-installed FFmpeg, self-healing autostart/watchdog + on-demand companion start (v2.9 native messaging)

## 🧩 How it works

`Chrome extension → http://127.0.0.1:8765 (local Flask server) → yt-dlp → ~/Downloads`

The server binds to `127.0.0.1` only and talks to the video sites directly from your machine.

## 📋 Requirements

| | Requirement |
| --- | --- |
| Chrome | 110+ (Manifest V3) |
| Windows | Nothing extra (bundled Python runtime) |
| macOS / Linux | Python 3.9+ |
| FFmpeg | Optional — auto-installed on first start (needed for 1080p+ and MP3) |

## ❓ Common fixes

| Problem | Fix |
| --- | --- |
| Bot check / sign-in required | Export browser cookies to `server/cookies.txt` and restart |
| No 1080p+ or MP3 | Wait for FFmpeg auto-install, or put `ffmpeg` on PATH (`YQD_AUTO_FFMPEG=0` opts out) |
| "Companion app is not running" | Re-run your OS `INSTALL_*` file; check `server/watchdog.log` |
| Outdated extractor | Run `update_ytdlp.bat` / `./update_ytdlp.sh` and restart |

## ⚖️ Legal & privacy

Everything runs locally — no accounts, analytics or uploads. For **personal, non-infringing use only**; respect copyright and the sites' Terms of Service. MIT licensed; built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and [Flask](https://flask.palletsprojects.com/).
