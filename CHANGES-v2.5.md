# v2.5 — Changelog (YouTube Quality Downloader)

Fixed build delivered 2026-11-29. Base: v2.4.0 from 11.zip. Verified by the
full offline test suite (53 tests: 48 existing + 5 new) and live end-to-end
runs of the companion server.

## 1. Download queue speed

- Parallel download pool raised from **3 to 6** slots (`server/server.py`,
  `MAX_CONCURRENT_DOWNLOADS = 6`). The popup hint text and docs updated.
- The subtitle sidecar pass no longer runs on a download worker: it used to
  execute synchronously AFTER a video finished and kept the worker slot busy
  for a whole extra yt-dlp extraction. It now runs in a background daemon
  thread (light cap of 12 in-flight threads), so the worker picks up the next
  queued job immediately.
- The sidecar pass also skips the network entirely when the main download
  pass already saved the caption file.

## 2. Scroll bars after 5 rows

- Popup: `Download queue` and `Recent downloads` each show ~5 rows and then
  scroll (slim rounded dark-theme scrollbar). The 12-row render cap on the
  queue was removed; Recent downloads now lists the last 20 history items
  instead of 5.
- On-page panel: the `Download queue` list scrolls after ~5 rows as well
  (`content.css`), Firefox gets `scrollbar-width: thin`.

## 3. Advanced multi-link auto-detection

- The popup batch box now extracts YouTube links from ANY pasted text —
  commas, spaces, prose, mixed separators, or URLs glued together with no
  separator at all (e.g. `https://youtu.be/ABChttps://youtu.be/XYZ`, a real
  bug from the server log where two links were downloaded as one broken URL).
- Watch / Shorts / Live / Embed / youtu.be / playlist links are all
  recognized, normalized to canonical URLs, junk params (`si`, `t`, `start`,
  `index`, `pp`, `feature`) stripped, and duplicates de-duplicated by video
  id / playlist id. A video link wins over its own `list=` parameter.
- Live feedback: a "Detected N link(s)" counter under the textarea updates as
  you type (duplicates are reported too).
- `background.js` adds a second normalization layer (`normalizeBatchUrls`)
  before every START_BATCH as defense-in-depth, and returns a clear error
  when nothing valid survived.

## 4. Full language names in the caption picker

- `/formats` subtitle items now carry `{"lang", "name", "auto"}` where `name`
  is the full English language name: taken from yt-dlp's own track name when
  present, otherwise from a built-in table of 305 codes (all ISO-639-1 plus
  the ISO-639-2/3 codes YouTube auto-captions use, legacy `iw`/`in`/`ji`,
  24 region variants like `pt-BR` -> `Portuguese (Brazil)`, `-orig` variants
  resolved to the base language).
- The panel picker renders "Afar (auto)", "Abkhazian (auto)", "Bengali"…
  instead of "aa (auto)", with `None` still first; unknown codes fall back to
  the raw language code. The track cap was raised from 60 to 150 entries.

## 5. Captions now actually download (the main fix)

- Caption language fallback variants: requesting `ar-orig` also accepts the
  `ar` track (`_subtitle_lang_variants` applied to both the main download and
  the sidecar pass) — auto-caption keys are often only available as the base
  code.
- The sidecar pass reuses the same session plumbing as the main download
  (cookies.txt, detected JS runtime, bundled FFmpeg, remembered player
  client) — previously it ran with bare options and died on YouTube's bot
  check, which is why caption sidecars so often never appeared.
- With FFmpeg present the sidecar pass converts auto-caption WebVTT into a
  proper `.srt` (`FFmpegSubtitlesConvertor`).
- The async sidecar thread can no longer overwrite a known-good sidecar path
  with `null`, and it resolves using the job's filename hint (works without a
  video id as well).
- The panel shows a small hint under the picker: captions are embedded into
  the video and saved as a sidecar file (FFmpeg) or saved next to it.

## 6. Extra bugs found while testing (all fixed)

- **Concurrent duplicate downloads corrupted each other**: queueing the same
  video several times at once (batch + retry, two tabs) made the jobs share
  `.part`/fragment files ("The downloaded file is empty" errors). Every job
  now downloads into its own private temp dir (`.yqd-tmp-<jobId>`), which is
  swept after the job ends. Live test: 8 concurrent jobs for one video -> all
  8 finished, one clean file, no leftovers.
- **Failed duplicate jobs could delete the winner's finished video** in the
  leftover cleanup (same `[id]` tag + fresh mtime). Cleanup now never deletes
  a completed, non-empty media file that a concurrently-running or
  just-finished job could own.
- Output-file resolution after a finished job failed when the progress hint
  pointed into the private temp dir; it now resolves the moved file by name
  first (MP3 conversion renames are still found).
- On-page panel could stay stuck on "Loading formats..." in the header after
  a failed load; the subtitle picker could show a bare "None" row for
  malformed track data; a failed render could leave a stale picker visible.
- `JOB_UPDATE` broadcasts now carry `subtitle_file` (both snake_case and
  camelCase) and it survives service-worker restarts, so the panel shows the
  saved caption file immediately.
- Docs: README + CONTRACT.md updated for v2.5 (6 slots, `name` field,
  batch normalization).

## Files changed

- `server/server.py` (v2.5.0)
- `extension/popup.html`, `extension/popup.js`, `extension/popup.css`
- `extension/content.js`, `extension/content.css`
- `extension/background.js`
- `tests/test_server.py` (5 new tests appended; one v2.3 test updated to
  wait for the now-async sidecar thread)
- `README.md`, `CONTRACT.md`
