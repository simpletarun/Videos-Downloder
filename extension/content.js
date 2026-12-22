/**
 * YouTube Quality Downloader — content script for https://www.youtube.com/*.
 *
 * Injects exactly ONE self-contained UI root element (#yqd-root) into the
 * page. Everything we render lives inside that root — YouTube's own DOM is
 * never modified or monkey-patched in any other way.
 *
 * UI pieces:
 *   - .yqd-fab   : floating action button, visible only on watch and
 *                  Shorts pages (/watch?v=..., /shorts/<id>).
 *   - .yqd-panel : dark themed panel (header + status + Video/Audio quality
 *                  sections + a 'Download queue' list mirroring the
 *                  server's global queue).
 *   - .yqd-toast : bottom-center toast for finished/failed downloads.
 *
 * Behaviour highlights:
 *   - Panel fetches video formats once per video (10-min server cache lives
 *     in the background worker) and renders quality buttons.
 *   - The 'Download queue' section mirrors the GLOBAL server queue: it is
 *     synced from GET_JOBS on every panel open and once per poller tick
 *     while open ({cached:true} snapshots are treated like fresh data).
 *   - Progress comes from merged channels: background JOB_UPDATE
 *     broadcasts, the GET_JOBS snapshot, and a 1 s GET_STATUS fallback
 *     poll for rows the snapshot did not cover.
 *   - SPA navigation is tracked via YouTube's 'yt-navigate-finish' event
 *     plus a 800 ms URL-change polling fallback.
 *   - Settings (showPageButton) are honoured live via chrome.storage.
 *
 * All CSS classes are prefixed "yqd-" and defined in content.css. All
 * user-visible strings are English. Every entry point is defensive: no
 * exception may ever leak into the page.
 */

(function () {
  'use strict';

  /* ------------------------------------------------------------------
   * Never run inside iframes (the manifest injects into the top frame
   * only, but this guard keeps us safe if that configuration changes).
   * ------------------------------------------------------------------ */
  try {
    if (window !== window.top) return;
  } catch (err) {
    /* ignore — assume top frame */
  }

  /* ==================================================================
   * SECTION 1 — Constants
   * ================================================================== */

  /** chrome.storage.sync key for the settings object (shared contract). */
  const SETTINGS_KEY = 'yqd_settings';

  /** Defaults used when nothing (or a partial object) is stored. */
  const DEFAULT_SETTINGS = {
    defaultQuality: '720p',
    defaultMode: 'video',
    showPageButton: true, // controls ONLY the FAB 'Download video' button
    showQuickButton: true, // controls ONLY the quick-download bolt button
    notify: true,
    subtitleLang: '', // v2: '' = no subtitles; e.g. 'en', 'hi'
  };

  /** Shorts-page test: /shorts/<11-char-id> (watch pages use ?v=). */
  const SHORTS_PATH_RE = /^\/shorts\/([A-Za-z0-9_-]{11})/;

  /** Fallback SPA-navigation check cadence (spec: 800 ms). */
  const NAV_CHECK_INTERVAL_MS = 800;

  /** Fallback GET_STATUS poll cadence (spec: 1 s). */
  const STATUS_POLL_INTERVAL_MS = 1000;

  /**
   * v2.4: while the panel is open and its info is missing because the
   * companion server is offline, the info load is silently retried every
   * 6 s (max ~40 attempts ≈ 4 min) so the panel recovers by itself the
   * moment the server is back - no page reload needed.
   */
  const OFFLINE_RETRY_INTERVAL_MS = 6000;
  const OFFLINE_RETRY_MAX_ATTEMPTS = 40;

  /**
   * Retry delays for an undefined sendMessage response (service worker was
   * asleep or restarting). v2.1: three attempts instead of one - a cold
   * service worker start after an extension reload needs a moment, and one
   * 300 ms retry was not always enough (users saw the 'Could not reach the
   * extension background worker' banner even though the extension was fine).
   */
  const RUNTIME_RETRY_DELAYS_MS = [300, 1000, 2500];

  /** Toast auto-hide delay (spec: 4 s). */
  const TOAST_AUTOHIDE_MS = 4000;

  /** How long to wait for document.body during boot (max ~10 s). */
  const BOOT_RETRY_MS = 200;
  const BOOT_MAX_ATTEMPTS = 50;

  /**
   * v2.4: friendly one-time-setup guidance shown in the panel status area
   * when GET_VIDEO_INFO failed AND a PING_SERVER probe confirms the server
   * is down. The installer file name is injected per OS via osInstallFile()
   * (same detection as the popup's setup card).
   */
  function offlineSetupMessage() {
    return (
      'Companion app is not running. One-time setup: double-click ' +
      osInstallFile() +
      ' in the extension folder (Mac: INSTALL_MAC.command, Linux: INSTALL_LINUX.sh). ' +
      'It then starts automatically - no server windows, ever.'
    );
  }

  /** Shown when even the background worker could not be reached. */
  const BACKGROUND_UNREACHABLE_MESSAGE =
    'Could not reach the extension background worker. Reload the page and try again.';

  /** Shown when the content script is orphaned (extension reloaded/updated). */
  const ORPHANED_MESSAGE =
    'The extension was updated or reloaded. Reconnecting - reloading this page...';

  /**
   * Orphan-recovery reload tuning: the guard window allows at most one
   * automatic reload per window (never a reload loop); the delay lets the
   * banner paint before the page actually reloads.
   */
  const AUTO_RELOAD_GUARD_MS = 8000;
  const AUTO_RELOAD_DELAY_MS = 1200;

  /** White download-arrow icon (Material-style), inline SVG — no images. */
  const FAB_SVG =
    '<svg viewBox="0 0 24 24" width="26" height="26" aria-hidden="true" focusable="false">' +
    '<path fill="currentColor" d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z"/>' +
    '</svg>';

  /** v2: one-click quick-download icon (bolt) — starts the default quality
   *  immediately without opening the panel. */
  const QUICK_SVG =
    '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false">' +
    '<path fill="currentColor" d="M13 2 3 14h6l-2 8 10-12h-6l2-8z"/>' +
    '</svg>';

  /** v2: cancel glyph for job rows. */
  const CANCEL_SVG =
    '<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true" focusable="false">' +
    '<path fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" d="M6 6l12 12M18 6L6 18"/>' +
    '</svg>';

  /** Simple × glyph for the panel close button, inline SVG. */
  const CLOSE_SVG =
    '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false">' +
    '<path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M6 6l12 12M18 6L6 18"/>' +
    '</svg>';

  /** v2.4: amber warning triangle for the panel's one-time-setup card. */
  const SETUP_WARN_SVG =
    '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false">' +
    '<path fill="currentColor" d="M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-6h-2v4h2v-4z"/>' +
    '</svg>';

  /* ==================================================================
   * SECTION 2 — Module state
   * ================================================================== */

  /** Set once boot() has finished; prevents double bootstrap. */
  let booted = false;
  let bootAttempts = 0;

  /* --- element references (created in buildUi) --- */
  let rootEl = null; // #yqd-root
  let fabEl = null; // .yqd-fab
  let quickBtnEl = null; // .yqd-quick-btn (v2 one-click download)
  let panelEl = null; // .yqd-panel
  let thumbImgEl = null; // .yqd-thumb img (v2 premium header)
  let titleEl = null; // .yqd-title (panel header)
  let metaEl = null; // .yqd-meta (v2: channel · duration line)
  let statusEl = null; // .yqd-status (loading / error banner)
  let filterInputEl = null; // .yqd-filter input (v2 quality search)
  let videoSectionEl = null; // .yqd-section wrapper for video qualities
  let videoListEl = null; // .yqd-quality-list inside the video section
  let audioSectionEl = null; // .yqd-section wrapper for audio qualities
  let audioListEl = null; // .yqd-quality-list inside the audio section
  let subWrapEl = null; // .yqd-sub-row (v2 subtitle picker)
  let subSelectEl = null; // .yqd-sub-select (v2 subtitle language picker)
  let subHintEl = null; // .yqd-sub-hint (caption-feedback line under the picker)
  let ffmpegBannerEl = null; // .yqd-ffmpeg-banner (v2.2 ffmpeg install status)
  let savePathEl = null; // .yqd-save-path (v2.2 configured save folder)
  let playlistWrapEl = null; // .yqd-playlist (v2 playlist section)
  let playlistTitleEl = null; // .yqd-playlist-title
  let playlistListEl = null; // .yqd-playlist-list
  let playlistBtnEl = null; // .yqd-playlist-dl button
  let jobsEl = null; // .yqd-jobs wrapper (hidden until first download)
  let jobsListEl = null; // .yqd-jobs-list
  let jobsClearBtnEl = null; // .yqd-jobs-clear ('Clear finished' pill)
  let toastEl = null; // .yqd-toast

  /* --- runtime flags / caches --- */
  let settingsLoaded = false; // FAB stays hidden until settings arrive
  let settings = Object.assign({}, DEFAULT_SETTINGS);
  let panelOpen = false;
  let currentVideoId = null; // video id of the page we are on (or null)
  let currentInfo = null; // last successfully fetched /formats payload
  let infoForVideoId = null; // video id that currentInfo belongs to
  let infoFetchInFlight = false; // guard against parallel info requests
  let toastTimer = null;
  let lastCheckedUrl = null; // for the 800 ms URL-change poll
  let quickBusy = false; // v2: one-click download in flight
  let playlistData = null; // v2: playlist entries for the current ?list=
  let playlistForVideoId = null; // v2: video id the playlist belongs to
  let playlistInFlight = false; // v2: guard against parallel playlist fetches
  let globalSyncInFlight = false; // only one GET_JOBS queue sync at a time
  let globalSyncCoveredIds = new Set(); // job ids covered by the latest GET_JOBS snapshot
  let offlineRetryTimer = null; // v2.4: server-offline auto-retry (single timer)
  let offlineRetryAttempts = 0; // v2.4: ticks used of the ~40 allowed
  let quietInfoRetry = false; // v2.4: true while the auto-retry polls silently

  /**
   * Every job row shown in the panel's Download queue: jobs started from
   * THIS page session PLUS every job of the GLOBAL server queue returned
   * by GET_JOBS. Keyed by job_id so rows are never duplicated:
   * Map<jobId, {state, progress, speed, eta, filename, filepath, title,
   *             error, qualityLabel, url, selector, mode, quality,
   *             subtitle, subtitleFile, queuePosition,
   *             els:{row,name,stateEl,fill,meta,pct,subfile,cancel,
   *                  retry,open}}>
   */
  const pageJobs = new Map();

  /* ==================================================================
   * SECTION 3 — Small utilities
   * ================================================================== */

  /** Central logging helper — everything goes through the '[YQD]' prefix. */
  function warn() {
    try {
      const args = ['[YQD]'].concat(Array.prototype.slice.call(arguments));
      console.warn.apply(console, args);
    } catch (err) {
      /* logging must never throw */
    }
  }

  /** Tiny DOM factory: createElement + optional class + optional text. */
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (typeof text === 'string' && text) node.textContent = text;
    return node;
  }

  /** True when this content script can no longer talk to the extension
   *  (the extension was reloaded/updated). Any chrome.runtime access
   *  throws 'Extension context invalidated' in that state. */
  function isContextOrphaned() {
    try {
      void chrome.runtime.getManifest();
      return false;
    } catch (err) {
      return true;
    }
  }

  /** True when the job state is a terminal one (no more progress expected). */
  function isTerminal(state) {
    return state === 'finished' || state === 'error' || state === 'cancelled';
  }

  /** Clamp a progress value into [0, 100], defaulting to 0. */
  function clampProgress(value) {
    const n = typeof value === 'number' && isFinite(value) ? value : 0;
    return Math.max(0, Math.min(100, n));
  }

  /** Human-readable label for a job state (used in progress rows). */
  function stateLabel(state) {
    switch (state) {
      case 'queued':
        return 'Queued';
      case 'downloading':
        return 'Downloading';
      case 'processing':
        return 'Processing';
      case 'finished':
        return 'Done';
      case 'error':
        return 'Failed';
      case 'cancelled': // was falling through to the raw lowercase state
        return 'Cancelled';
      default:
        return state ? String(state) : '…';
    }
  }

  /**
   * Format a size given in megabytes: 184.2 => "184 MB", 3.1 => "3.1 MB",
   * 1234 => "1.2 GB". Returns null for missing/invalid values.
   */
  function formatSize(mb) {
    if (typeof mb !== 'number' || !isFinite(mb) || mb <= 0) return null;
    if (mb >= 1024) {
      return (mb / 1024).toFixed(1).replace(/\.0$/, '') + ' GB';
    }
    if (mb >= 10) return String(Math.round(mb)) + ' MB';
    return mb.toFixed(1) + ' MB';
  }

  /** Prefix a formatted size with '≈' when the server flagged it estimated. */
  function sizeLabel(entry) {
    const size = formatSize(entry && entry.filesize_mb);
    if (!size) return null;
    return (entry && entry.size_estimated ? '\u2248 ' : '') + size;
  }

  /** Video button label, e.g. "1080p - MP4 - 184 MB" (size omitted if null). */
  function videoLabel(f) {
    const parts = [];
    parts.push(f.quality || (f.height ? f.height + 'p' : 'Video'));
    if (f.ext) parts.push(String(f.ext).toUpperCase());
    const size = sizeLabel(f);
    if (size) parts.push(size);
    return parts.join(' - ');
  }

  /** Audio button label, e.g. "MP3 320kbps - 12.5 MB" (size omitted if null). */
  function audioLabel(a) {
    const parts = [];
    if (a && a.quality) parts.push(String(a.quality));
    const size = sizeLabel(a);
    if (size) parts.push(size);
    return parts.join(' - ') || 'Audio';
  }

  /* ==================================================================
   * SECTION 4 — Page / URL helpers
   * ================================================================== */

  /**
   * The 11-char video id of the current page, or null.
   * Works on both /watch?v=... pages and /shorts/<id> pages.
   */
  function getVideoId() {
    try {
      const v = new URLSearchParams(location.search).get('v');
      if (v && v.trim()) return v.trim();
      const m = location.pathname.match(SHORTS_PATH_RE);
      return m ? m[1] : null;
    } catch (err) {
      return null;
    }
  }

  /**
   * True on pages where downloading is supported: /watch?v=... AND
   * /shorts/<id> (never home, channel, search, ...).
   */
  function isWatchPage() {
    try {
      const path = location.pathname;
      if (path === '/watch' && !!getVideoId()) return true;
      return SHORTS_PATH_RE.test(path);
    } catch (err) {
      return false;
    }
  }

  /** Canonical URL form sent to the companion server. */
  function canonicalUrl(videoId) {
    return 'https://www.youtube.com/watch?v=' + encodeURIComponent(videoId);
  }

  /**
   * v2.4: the installer file the user double-clicks for the one-time
   * autostart setup, chosen by OS (same detection as the popup). Windows
   * is the safe default when the platform string is unrecognised.
   */
  function osInstallFile() {
    try {
      const platform =
        (navigator.userAgentData && navigator.userAgentData.platform) ||
        navigator.platform ||
        '';
      const p = String(platform).toLowerCase();
      if (
        p.indexOf('mac') !== -1 ||
        p.indexOf('iphone') !== -1 ||
        p.indexOf('ipad') !== -1
      ) {
        return 'INSTALL_MAC.command';
      }
      if (p.indexOf('linux') !== -1 || p.indexOf('x11') !== -1) {
        return 'INSTALL_LINUX.sh';
      }
    } catch (err) {
      /* fall through to the Windows default */
    }
    return 'INSTALL_WINDOWS.bat';
  }

  /** Guard: the content-script world has the APIs we depend on. */
  function hasChromeApis() {
    try {
      return (
        typeof chrome !== 'undefined' &&
        !!chrome.runtime &&
        !!chrome.storage &&
        !!chrome.storage.sync
      );
    } catch (err) {
      return false;
    }
  }

  /* ==================================================================
   * SECTION 5 — Runtime messaging (retry until the worker answers)
   * ================================================================== */

  /**
   * chrome.runtime.sendMessage wrapper returning a Promise that ALWAYS
   * resolves (never rejects). On an undefined response (service worker
   * asleep/restarting) it retries up to RUNTIME_RETRY_DELAYS_MS.length
   * times with growing delays. A thrown 'Extension context invalidated'
   * error means this content script is orphaned - no retry can help.
   */
  function sendRuntimeMessage(message) {
    return new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (!settled) {
          settled = true;
          resolve(value);
        }
      };

      let attemptIndex = 0; // which retry delay comes next

      function onResponse(response) {
        // Reading lastError marks it "checked" and silences Chrome warnings.
        void chrome.runtime.lastError;
        if (response !== undefined && response !== null) {
          finish(response);
          return;
        }
        if (attemptIndex < RUNTIME_RETRY_DELAYS_MS.length) {
          const wait = RUNTIME_RETRY_DELAYS_MS[attemptIndex];
          attemptIndex += 1;
          setTimeout(trySend, wait);
          return;
        }
        finish(undefined);
      }

      function trySend() {
        let call;
        try {
          call = chrome.runtime.sendMessage(message, onResponse);
        } catch (err) {
          // "Extension context invalidated" (extension reloaded) or similar —
          // nothing to retry against; the page itself must be reloaded.
          finish(undefined);
          return;
        }
        // When both callback and promise forms exist, swallow a promise
        // rejection so the callback path above stays authoritative.
        if (call && typeof call.catch === 'function') {
          call.catch(() => {});
        }
      }

      trySend();
    });
  }

  /**
   * v2.4: one-shot PING_SERVER probe. True only when the background worker
   * answered AND the companion server is actually running. Used to confirm
   * the offline state before the panel shows the one-time-setup card (and
   * to keep the pre-existing background-unreachable path distinct).
   */
  async function pingServer() {
    try {
      const res = await sendRuntimeMessage({ type: 'PING_SERVER' });
      return !!(res && res.ok && res.running);
    } catch (err) {
      return false;
    }
  }

  /* ==================================================================
   * SECTION 6 — UI construction (idempotent, single #yqd-root)
   * ================================================================== */

  /** Build a quality section (title + empty button list), hidden by default. */
  function buildSection(labelText) {
    const sectionEl = el('div', 'yqd-section');
    sectionEl.hidden = true;
    sectionEl.appendChild(el('div', 'yqd-section-title', labelText));
    const list = el('div', 'yqd-quality-list');
    sectionEl.appendChild(list);
    return sectionEl;
  }

  /**
   * Create the whole UI. Safe to call again (e.g. after an extension
   * reload re-injects the script): a stale root from a previous injection
   * of OUR OWN script is removed first, so exactly one root ever exists.
   */
  function buildUi() {
    const stale = document.getElementById('yqd-root');
    if (stale && stale.parentNode) stale.parentNode.removeChild(stale);

    rootEl = document.createElement('div');
    rootEl.id = 'yqd-root';

    /* --- floating action button (opens the panel) ------------------- */
    fabEl = document.createElement('button');
    fabEl.type = 'button';
    fabEl.className = 'yqd-fab';
    fabEl.setAttribute('aria-label', 'Download video - open quality panel');
    fabEl.title = 'Download video - open quality panel';
    fabEl.hidden = true; // visibility is decided by updateVisibility()
    fabEl.innerHTML = FAB_SVG; // static SVG constant — no user data
    fabEl.addEventListener('click', togglePanel);

    /* --- v2: one-click quick-download button (default quality) ------ */
    quickBtnEl = document.createElement('button');
    quickBtnEl.type = 'button';
    quickBtnEl.className = 'yqd-quick-btn';
    quickBtnEl.setAttribute('aria-label', 'Quick download - one click with default quality');
    quickBtnEl.title = 'Quick download: one click, default quality';
    quickBtnEl.hidden = true;
    quickBtnEl.innerHTML = QUICK_SVG;
    quickBtnEl.addEventListener('click', quickDownload);

    /* --- panel ------------------------------------------------------- */
    panelEl = document.createElement('div');
    panelEl.className = 'yqd-panel';
    panelEl.hidden = true; // hidden by default
    panelEl.setAttribute('role', 'dialog');
    panelEl.setAttribute('aria-label', 'Download options');

    const header = el('div', 'yqd-panel-header');
    const thumbWrap = el('div', 'yqd-thumb');
    thumbImgEl = document.createElement('img');
    thumbImgEl.alt = '';
    thumbImgEl.hidden = true; // shown once the /formats thumbnail arrives
    thumbImgEl.referrerPolicy = 'no-referrer';
    thumbWrap.appendChild(thumbImgEl);

    const headText = el('div', 'yqd-head-text');
    titleEl = el('div', 'yqd-title');
    metaEl = el('div', 'yqd-meta');
    metaEl.hidden = true;
    headText.appendChild(titleEl);
    headText.appendChild(metaEl);

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'yqd-close-btn';
    closeBtn.setAttribute('aria-label', 'Close');
    closeBtn.title = 'Close';
    closeBtn.innerHTML = CLOSE_SVG;
    closeBtn.addEventListener('click', closePanel);
    header.appendChild(thumbWrap);
    header.appendChild(headText);
    header.appendChild(closeBtn);

    const body = el('div', 'yqd-panel-body');

    statusEl = el('div', 'yqd-status');
    statusEl.hidden = true;

    // v2: quality filter (search) box above the lists.
    const filterWrap = el('div', 'yqd-filter-wrap');
    filterInputEl = document.createElement('input');
    filterInputEl.type = 'text';
    filterInputEl.className = 'yqd-filter';
    filterInputEl.placeholder = 'Filter qualities... (e.g. 1080, mp3)';
    filterInputEl.setAttribute('aria-label', 'Filter quality list');
    filterInputEl.addEventListener('input', applyQualityFilter);
    filterWrap.appendChild(filterInputEl);

    // v2.2: FFmpeg install-status banner (informational, not an error).
    ffmpegBannerEl = el('div', 'yqd-ffmpeg-banner');
    ffmpegBannerEl.hidden = true;

    // v2.2: one-line "Saving to: <folder>" readout (shown when the server
    // reports its configured download directory).
    savePathEl = el('div', 'yqd-save-path');
    savePathEl.hidden = true;

    videoSectionEl = buildSection('Video');
    videoListEl = videoSectionEl.querySelector('.yqd-quality-list');
    audioSectionEl = buildSection('Audio');
    audioListEl = audioSectionEl.querySelector('.yqd-quality-list');

    // v2: subtitle language picker.
    subWrapEl = el('div', 'yqd-sub-row');
    subWrapEl.appendChild(el('span', 'yqd-sub-label', 'Subtitles:'));
    subSelectEl = document.createElement('select');
    subSelectEl.className = 'yqd-sub-select';
    subSelectEl.setAttribute('aria-label', 'Subtitle language');
    subSelectEl.appendChild(new Option('None', ''));
    subSelectEl.addEventListener('change', () => {
      try {
        // Persist the choice so every future download (panel, popup,
        // quick download) uses the same subtitle language.
        const value = subSelectEl && subSelectEl.value ? subSelectEl.value : '';
        settings.subtitleLang = value;
        const send = sendRuntimeMessage({
          type: 'SAVE_SETTINGS',
          settings: { subtitleLang: value },
        });
        if (send && typeof send.then === 'function') send.catch(() => {});
        // Keep the caption-delivery hint in sync with the new selection
        // (selecting 'None' hides it again).
        updateSubHint();
      } catch (err) {
        warn('subtitle select change failed:', err);
      }
    });
    subWrapEl.appendChild(subSelectEl);
    // Tiny muted caption-feedback line under the picker; updateSubHint()
    // fills/hides it once info renders and on every selection change.
    subHintEl = el('div', 'yqd-sub-hint');
    subHintEl.hidden = true;
    subWrapEl.appendChild(subHintEl);
    subWrapEl.hidden = true; // shown when the video offers subtitle tracks

    // v2: playlist section (visible when the page URL has ?list=...).
    playlistWrapEl = el('div', 'yqd-playlist');
    playlistWrapEl.hidden = true;
    playlistTitleEl = el('div', 'yqd-playlist-title');
    playlistListEl = el('div', 'yqd-playlist-list');
    playlistBtnEl = document.createElement('button');
    playlistBtnEl.type = 'button';
    playlistBtnEl.className = 'yqd-playlist-dl';
    playlistBtnEl.textContent = 'Download all videos';
    playlistBtnEl.addEventListener('click', downloadPlaylist);
    playlistWrapEl.appendChild(playlistTitleEl);
    playlistWrapEl.appendChild(playlistListEl);
    playlistWrapEl.appendChild(playlistBtnEl);

    // The queue section shows the GLOBAL server queue. Its flex header
    // holds the title plus a 'Clear finished' pill (hidden until at least
    // one tracked job is terminal).
    jobsEl = el('div', 'yqd-jobs');
    jobsEl.hidden = true;
    const jobsHeader = el('div', 'yqd-jobs-header');
    jobsHeader.appendChild(el('span', 'yqd-section-title', 'Download queue'));
    jobsClearBtnEl = document.createElement('button');
    jobsClearBtnEl.type = 'button';
    jobsClearBtnEl.className = 'yqd-jobs-clear';
    jobsClearBtnEl.textContent = 'Clear finished';
    jobsClearBtnEl.title = 'Remove finished, failed and cancelled rows from the queue';
    jobsClearBtnEl.setAttribute('aria-label', 'Clear finished downloads');
    jobsClearBtnEl.hidden = true;
    jobsClearBtnEl.addEventListener('click', clearFinishedJobs);
    jobsHeader.appendChild(jobsClearBtnEl);
    jobsEl.appendChild(jobsHeader);
    jobsListEl = el('div', 'yqd-jobs-list');
    jobsEl.appendChild(jobsListEl);

    body.appendChild(statusEl);
    body.appendChild(filterWrap);
    body.appendChild(ffmpegBannerEl);
    body.appendChild(playlistWrapEl);
    body.appendChild(videoSectionEl);
    body.appendChild(audioSectionEl);
    body.appendChild(subWrapEl);
    body.appendChild(savePathEl);
    body.appendChild(jobsEl);

    panelEl.appendChild(header);
    panelEl.appendChild(body);

    /* --- toast -------------------------------------------------------- */
    toastEl = el('div', 'yqd-toast');
    toastEl.hidden = true;
    toastEl.setAttribute('role', 'status');
    toastEl.setAttribute('aria-live', 'polite');

    rootEl.appendChild(panelEl);
    rootEl.appendChild(fabEl);
    rootEl.appendChild(quickBtnEl);
    rootEl.appendChild(toastEl);

    // The single mutation we ever perform on the page's DOM.
    document.body.appendChild(rootEl);
  }

  /* ==================================================================
   * SECTION 7 — Visibility & settings
   * ================================================================== */

  /**
   * Decide which floating buttons (and the panel) may be visible:
   *   - settings must have loaded (avoids a flash before the toggles are
   *     known),
   *   - we must be on a watch or Shorts page,
   *   - settings.showPageButton controls only the FAB,
   *     settings.showQuickButton only the quick-download bolt — they hide
   *     and show independently (defaults keep both visible).
   * The panel is closed only when NEITHER button is allowed.
   */
  function updateVisibility() {
    try {
      if (!fabEl || !panelEl) return;
      if (!settingsLoaded) {
        fabEl.hidden = true;
        if (quickBtnEl) quickBtnEl.hidden = true;
        if (panelOpen) closePanel();
        return;
      }
      // v2: the two buttons hide/show independently — showPageButton
      // controls only the FAB, showQuickButton only the bolt button.
      const pageAllowed = isWatchPage() && settings.showPageButton !== false;
      const quickAllowed = isWatchPage() && settings.showQuickButton !== false;
      fabEl.hidden = !pageAllowed;
      if (quickBtnEl) quickBtnEl.hidden = !quickAllowed;
      // The panel serves both buttons; close it only when neither may show.
      if (panelOpen && !pageAllowed && !quickAllowed) closePanel();
    } catch (err) {
      warn('updateVisibility failed:', err);
    }
  }

  /**
   * Read settings straight from chrome.storage.sync (no round-trip through
   * the background worker — the storage API is available to content scripts
   * and keeps working even while the service worker is asleep).
   */
  async function loadSettings() {
    try {
      const stored = await chrome.storage.sync.get(SETTINGS_KEY);
      const raw = stored ? stored[SETTINGS_KEY] : null;
      settings = Object.assign(
        {},
        DEFAULT_SETTINGS,
        raw && typeof raw === 'object' ? raw : {}
      );
    } catch (err) {
      warn('could not read settings:', err);
      settings = Object.assign({}, DEFAULT_SETTINGS);
    } finally {
      settingsLoaded = true;
      updateVisibility();
    }
  }

  /** Live-sync: react to settings changes made in the options/popup UI. */
  function attachStorageListener() {
    try {
      chrome.storage.onChanged.addListener((changes, area) => {
        try {
          if (area !== 'sync' || !changes) return;
          if (!Object.prototype.hasOwnProperty.call(changes, SETTINGS_KEY)) return;
          const next = changes[SETTINGS_KEY] ? changes[SETTINGS_KEY].newValue : null;
          settings = Object.assign(
            {},
            DEFAULT_SETTINGS,
            next && typeof next === 'object' ? next : {}
          );
          settingsLoaded = true;
          updateVisibility();
        } catch (err) {
          warn('settings change handling failed:', err);
        }
      });
    } catch (err) {
      warn('could not attach storage listener:', err);
    }
  }

  /* ==================================================================
   * SECTION 8 — Panel open/close + info loading
   * ================================================================== */

  function openPanel() {
    try {
      if (!panelEl) return;
      panelEl.hidden = false;
      panelOpen = true;
      maybeLoadInfo();
      // The queue section mirrors the GLOBAL server queue — paint it
      // immediately on every open (async, fire-and-forget; failures stay
      // quiet and the next poller tick retries).
      syncGlobalJobs();
    } catch (err) {
      warn('openPanel failed:', err);
    }
  }

  function closePanel() {
    try {
      if (!panelEl) return;
      panelEl.hidden = true;
      panelOpen = false;
      stopOfflineAutoRetry(); // v2.4: no background retries while closed
    } catch (err) {
      warn('closePanel failed:', err);
    }
  }

  /** FAB click: toggle the panel. */
  function togglePanel() {
    try {
      if (!panelEl) return;
      if (panelEl.hidden) openPanel();
      else closePanel();
    } catch (err) {
      warn('togglePanel failed:', err);
    }
  }

  /**
   * Fetch formats only when we do not already have them for this video
   * ("first open per video" rule; retries are possible via the error
   * banner's Retry button).
   */
  function maybeLoadInfo() {
    try {
      if (!currentVideoId) return; // not a watch page
      if (infoForVideoId === currentVideoId && currentInfo) return; // cached
      // Return the promise so the v2.4 silent auto-retry can await the
      // whole load (fire-and-forget callers simply ignore the return value).
      return refreshInfo();
    } catch (err) {
      warn('maybeLoadInfo failed:', err);
    }
  }

  /** Status area helpers ------------------------------------------------ */

  function showLoading(message) {
    try {
      if (!statusEl) return;
      statusEl.textContent = '';
      const row = el('div', 'yqd-loading');
      const spinner = el('span', 'yqd-spinner');
      row.appendChild(spinner);
      row.appendChild(el('span', 'yqd-loading-text', message));
      statusEl.appendChild(row);
      statusEl.hidden = false;
    } catch (err) {
      warn('showLoading failed:', err);
    }
  }

  /**
   * One-shot automatic page reload used to recover an orphaned content
   * script (extension reloaded/updated). An anti-loop guard in sessionStorage
   * allows at most one automatic reload per AUTO_RELOAD_GUARD_MS so a broken
   * extension can never wedge the tab into a reload loop.
   * Returns true when a reload was scheduled.
   */
  function maybeAutoReload() {
    try {
      const last = Number(sessionStorage.getItem('yqd_auto_reload_at') || 0);
      if (Date.now() - last > AUTO_RELOAD_GUARD_MS) {
        sessionStorage.setItem('yqd_auto_reload_at', String(Date.now()));
        setTimeout(() => { try { location.reload(); } catch (err) { warn('auto reload failed:', err); } }, AUTO_RELOAD_DELAY_MS);
        return true;
      }
    } catch (err) { warn('auto reload guard failed:', err); }
    return false;
  }

  /**
   * Single handler for "the background worker did not answer". When this
   * content script is orphaned (extension reloaded/updated) no message
   * retry can ever succeed - only a page reload re-injects the script - so
   * trigger one automatically and tell the user what is happening.
   */
  function showBackgroundUnreachable() {
    try {
      if (isContextOrphaned()) {
        if (maybeAutoReload()) {
          // No buttons: the page reloads itself in AUTO_RELOAD_DELAY_MS.
          showErrorBanner(ORPHANED_MESSAGE, { buttons: false });
        } else {
          // Reload-loop protection fired; fall back to a manual button.
          showErrorBanner(
            'The extension was updated or reloaded. Click Reload page to reconnect.',
            { reload: true }
          );
        }
        return;
      }
    } catch (err) {
      warn('showBackgroundUnreachable failed:', err);
    }
    showErrorBanner(BACKGROUND_UNREACHABLE_MESSAGE, { reload: true });
  }

  /**
   * v2.4: friendly one-time-setup card (amber, visually distinct from the
   * red error banner) shown in the status area when GET_VIDEO_INFO failed
   * AND a PING_SERVER probe confirmed the companion server is down. Keeps
   * the standard Retry button, and startOfflineAutoRetry() recovers the
   * panel by itself the moment the server comes back.
   */
  function showSetupGuidance() {
    try {
      if (!statusEl) return;
      // The provisional 'Loading formats...' header must never outlive the
      // load result — clear it when the setup card takes over the status.
      if (titleEl && titleEl.textContent === 'Loading formats...') setTitle('');
      statusEl.textContent = '';
      const card = el('div', 'yqd-setup-card');
      const head = el('div', 'yqd-setup-head');
      const icon = el('span', 'yqd-setup-icon');
      icon.innerHTML = SETUP_WARN_SVG; // static SVG constant — no user data
      head.appendChild(icon);
      head.appendChild(el('span', 'yqd-setup-title', 'Companion app is not running'));
      card.appendChild(head);
      card.appendChild(el('div', 'yqd-setup-text', offlineSetupMessage()));
      const actions = el('div', 'yqd-error-actions');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'yqd-retry-btn';
      retry.textContent = 'Retry';
      retry.addEventListener('click', () => {
        try {
          // Manual attempt: stop the silent watcher first, then re-run the
          // normal load path. If the server is still down, refreshInfo()
          // re-shows this card and re-arms the watcher.
          stopOfflineAutoRetry();
          hideStatus();
          maybeLoadInfo();
        } catch (err) {
          warn('setup retry click failed:', err);
        }
      });
      actions.appendChild(retry);
      card.appendChild(actions);
      statusEl.appendChild(card);
      statusEl.hidden = false;
    } catch (err) {
      warn('showSetupGuidance failed:', err);
    }
  }

  /**
   * v2.4: stop the silent server-back watcher (idempotent; also resets the
   * attempt counter). Called on success, panel close, video change and
   * before every restart so a second timer can never stack.
   */
  function stopOfflineAutoRetry() {
    try {
      if (offlineRetryTimer !== null) {
        clearInterval(offlineRetryTimer);
        offlineRetryTimer = null;
      }
      offlineRetryAttempts = 0;
    } catch (err) {
      warn('stopOfflineAutoRetry failed:', err);
    }
  }

  /**
   * v2.4: silent recovery watcher. While the panel is open and its info is
   * missing because the companion server is offline, retry the info load
   * every 6 s (max ~40 attempts ≈ 4 min). Each tick runs maybeLoadInfo()
   * with quietInfoRetry set, so loading spinners and error banners stay
   * suppressed — the setup card remains untouched while the server is still
   * down. On the first success the panel renders normally and a toast
   * announces the recovery.
   *
   * Stop conditions: success, panel closed (closePanel), video changed
   * (onNav), attempts used up. A single module-level timer means repeated
   * startOfflineAutoRetry() calls never stack duplicate intervals.
   */
  function startOfflineAutoRetry() {
    stopOfflineAutoRetry();
    offlineRetryTimer = setInterval(async () => {
      const myTimerId = offlineRetryTimer; // identity of THIS watcher
      try {
        if (!panelOpen || !currentVideoId || infoForVideoId === currentVideoId) {
          stopOfflineAutoRetry();
          return;
        }
        offlineRetryAttempts += 1;
        if (offlineRetryAttempts > OFFLINE_RETRY_MAX_ATTEMPTS) {
          stopOfflineAutoRetry();
          return;
        }
        quietInfoRetry = true;
        try {
          await maybeLoadInfo();
        } finally {
          quietInfoRetry = false;
        }
        // The watcher may have been stopped/superseded while the request
        // was in flight (panel closed, video change, manual Retry).
        if (offlineRetryTimer !== myTimerId) return;
        // refreshInfo fills currentInfo + infoForVideoId on success.
        if (currentInfo && infoForVideoId === currentVideoId) {
          stopOfflineAutoRetry();
          showToast('Companion app is back online', false);
        }
      } catch (err) {
        quietInfoRetry = false;
        warn('offline auto retry failed:', err);
      }
    }, OFFLINE_RETRY_INTERVAL_MS);
  }

  /**
   * Red-tinted error banner with a Retry button. message is inserted via
   * textContent only, so server-provided strings can never inject HTML.
   * v2.1: opts.reload adds a 'Reload page' button - shown for background-
   * unreachable errors where reloading the page re-injects the content
   * script (the fix after an extension update/reload).
   * v2.2: opts.buttons === false renders a bare banner with no buttons
   * (used for the orphan auto-reload state where the page reloads itself
   * shortly). The Retry button reloads the page when the context is
   * orphaned - no message retry can recover a stale context.
   */
  function showErrorBanner(message, opts) {
    try {
      if (!statusEl) return;
      // Same guard as showSetupGuidance: a failed load must not leave the
      // provisional 'Loading formats...' text stuck in the panel header.
      if (titleEl && titleEl.textContent === 'Loading formats...') setTitle('');
      statusEl.textContent = '';
      const banner = el('div', 'yqd-error-banner');
      banner.appendChild(el('span', 'yqd-error-text', message));
      if (!opts || opts.buttons !== false) {
        const actions = el('div', 'yqd-error-actions');
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'yqd-retry-btn';
        retry.textContent = 'Retry';
        retry.addEventListener('click', () => {
          try {
            if (isContextOrphaned()) {
              // A stale context can never recover through messaging; only
              // a page reload re-injects the content script. A deliberate
              // user click may reload immediately (the auto-reload guard
              // only protects against AUTOMATIC reload loops).
              location.reload();
              return;
            }
            // Re-run the normal load path first: maybeLoadInfo() re-uses
            // cached info when possible and only refetches when needed;
            // refreshInfo's two-attempt loop decides when the hard failure
            // banner may return (only after failing twice).
            hideStatus();
            maybeLoadInfo();
          } catch (err) {
            warn('retry click failed:', err);
          }
        });
        actions.appendChild(retry);
        if (opts && opts.reload) {
          const reload = document.createElement('button');
          reload.type = 'button';
          reload.className = 'yqd-retry-btn';
          reload.textContent = 'Reload page';
          reload.addEventListener('click', () => {
            try {
              location.reload();
            } catch (err) {
              warn('reload click failed:', err);
            }
          });
          actions.appendChild(reload);
        }
        banner.appendChild(actions);
      }
      statusEl.appendChild(banner);
      statusEl.hidden = false;
    } catch (err) {
      warn('showErrorBanner failed:', err);
    }
  }

  function hideStatus() {
    try {
      if (!statusEl) return;
      statusEl.textContent = '';
      statusEl.hidden = true;
    } catch (err) {
      /* ignore */
    }
  }

  function setTitle(text) {
    try {
      if (titleEl) titleEl.textContent = text || '';
    } catch (err) {
      /* ignore */
    }
  }

  /**
   * Ask the background worker for GET_VIDEO_INFO and render the quality
   * buttons. The background owns a 10-minute cache, so repeated opens are
   * cheap; a first-open failure shows the error banner (with Retry).
   * v2: also fetches the playlist (?list=...) in the background and fills
   * the subtitle picker from the info payload.
   */
  async function refreshInfo() {
    try {
      if (!currentVideoId || infoFetchInFlight) return;
      infoFetchInFlight = true;
      const videoId = currentVideoId;
      try {
        if (!quietInfoRetry) {
          // v2.4: the silent auto-retry keeps the setup card untouched (no
          // loading flicker) — only user-driven loads repaint the status.
          showLoading('Loading formats...');
          if (!titleEl || !titleEl.textContent) setTitle('Loading formats...');
        }

        // Two full messaging attempts per refresh: sendRuntimeMessage
        // already retries a sleeping service worker several times, and
        // this second round implements the "hard failure only after two
        // failed attempts" rule so one transient hiccup never flips the
        // panel straight back to the unreachable banner.
        let res = null;
        for (let attempt = 0; attempt < 2 && !res; attempt += 1) {
          res = await sendRuntimeMessage({
            type: 'GET_VIDEO_INFO',
            url: canonicalUrl(videoId),
          });
          // The user may have navigated away while we were waiting.
          if (videoId !== currentVideoId) return;
        }

        if (!res) {
          if (!quietInfoRetry) showBackgroundUnreachable();
          return;
        }
        if (!res.ok) {
          if (quietInfoRetry) return; // silent retry: never repaint the card
          if (res.running === false) {
            // v2.4: confirm the offline state with a quick PING_SERVER probe
            // before showing the one-time-setup card (a formats failure with
            // the server actually up keeps the plain error banner).
            const serverDown = !(await pingServer());
            if (videoId !== currentVideoId) return; // navigated away mid-probe
            if (serverDown) {
              showSetupGuidance();
              startOfflineAutoRetry();
            } else {
              showErrorBanner(res.error || 'Failed to load video formats.');
            }
          } else {
            showErrorBanner(res.error || 'Failed to load video formats.');
          }
          return;
        }
        const info = res.info;
        if (!info || typeof info !== 'object') {
          showErrorBanner('Companion app returned unexpected data.');
          return;
        }
        currentInfo = info;
        infoForVideoId = videoId;
        renderInfo(info);
        maybeFetchPlaylist(videoId); // v2: async, does not block the panel
      } finally {
        infoFetchInFlight = false;
      }
    } catch (err) {
      infoFetchInFlight = false;
      warn('refreshInfo failed:', err);
      try {
        showErrorBanner('Unexpected error while loading formats.');
      } catch (e2) {
        /* ignore */
      }
    }
  }

  /** v2: read the playlist id (?list=...) from the current page URL. */
  function getPlaylistId() {
    try {
      if (location.pathname !== '/watch') return null;
      const listId = new URLSearchParams(location.search).get('list');
      return listId && listId.trim() ? listId.trim() : null;
    } catch (err) {
      return null;
    }
  }

  /**
   * v2: fetch the playlist entries for the current page in the background.
   * Failures are silent - the single-video panel keeps working.
   */
  async function maybeFetchPlaylist(videoId) {
    try {
      const listId = getPlaylistId();
      if (!listId) return;
      if (playlistForVideoId === videoId && playlistData) {
        renderPlaylist(); // already have it for this video
        return;
      }
      if (playlistInFlight) return;
      playlistInFlight = true;
      try {
        const res = await sendRuntimeMessage({
          type: 'GET_VIDEO_INFO',
          url: 'https://www.youtube.com/playlist?list=' + encodeURIComponent(listId),
          playlist: true,
        });
        if (videoId !== currentVideoId) return; // navigated away
        if (res && res.ok && res.playlist && Array.isArray(res.entries)) {
          playlistData = {
            title: res.title || 'Playlist',
            count: typeof res.count === 'number' ? res.count : res.entries.length,
            entries: res.entries,
          };
          playlistForVideoId = videoId;
          renderPlaylist();
        }
      } finally {
        playlistInFlight = false;
      }
    } catch (err) {
      playlistInFlight = false;
      warn('maybeFetchPlaylist failed:', err);
    }
  }

  /** v2: paint the playlist section from playlistData. */
  function renderPlaylist() {
    try {
      if (!playlistWrapEl || !playlistData) return;
      const entries = Array.isArray(playlistData.entries) ? playlistData.entries : [];
      playlistTitleEl.textContent =
        'Playlist: ' + playlistData.title + ' (' + entries.length + ' videos)';
      playlistListEl.textContent = '';
      entries.slice(0, 8).forEach((entry, index) => {
        const item = el('div', 'yqd-playlist-item');
        item.appendChild(
          el('span', 'yqd-playlist-num', String(index + 1) + '.')
        );
        item.appendChild(
          el('span', 'yqd-playlist-name', String(entry.title || entry.video_id || ''))
        );
        playlistListEl.appendChild(item);
      });
      if (entries.length > 8) {
        playlistListEl.appendChild(
          el('div', 'yqd-playlist-more', '... and ' + (entries.length - 8) + ' more')
        );
      }
      playlistWrapEl.hidden = false;
    } catch (err) {
      warn('renderPlaylist failed:', err);
    }
  }

  /**
   * v2: queue every playlist entry as its own download at the default
   * quality (START_BATCH). The selector is built from the current info's
   * ffmpeg flag so machines without ffmpeg stay correct (the server
   * re-checks and sanitises it anyway).
   */
  async function downloadPlaylist() {
    try {
      if (!playlistData || !currentVideoId) return;
      const entries = (playlistData.entries || [])
        .filter((entry) => entry && typeof entry.url === 'string' && entry.url)
        .slice(0, 200);
      if (!entries.length) return;
      const ffmpeg = !!(currentInfo && currentInfo.ffmpeg);
      const height = parseInt(String(settings.defaultQuality), 10) || 720;
      const selector = ffmpeg
        ? 'bestvideo[height<=' + height + ']+bestaudio/best[height<=' + height + ']'
        : 'best[height<=' + height + ']/best';
      playlistBtnEl.disabled = true;
      playlistBtnEl.textContent = 'Queuing ' + entries.length + ' videos...';
      const res = await sendRuntimeMessage({
        type: 'START_BATCH',
        urls: entries.map((entry) => entry.url),
        selector: selector,
        mode: 'video',
        quality: settings.defaultQuality || '720p',
        title: playlistData.title || null,
        subtitle: settings.subtitleLang || null,
      });
      if (res && res.ok) {
        showToast('Queued ' + (res.count || entries.length) + ' playlist videos', false);
        (res.jobIds || []).forEach((jobId) => {
          addJobRow(jobId, {
            state: 'queued',
            progress: 0,
            qualityLabel: settings.defaultQuality || '720p',
            quality: settings.defaultQuality || '720p',
            mode: 'video',
            title: playlistData.title || null,
          });
        });
      } else {
        showErrorBanner(
          res && res.error ? res.error : 'Could not queue the playlist.'
        );
      }
    } catch (err) {
      warn('downloadPlaylist failed:', err);
      showErrorBanner('Unexpected error while queuing the playlist.');
    } finally {
      if (playlistBtnEl) {
        playlistBtnEl.disabled = false;
        playlistBtnEl.textContent = 'Download all videos';
      }
    }
  }

  /** Render title + video/audio quality buttons from a /formats payload. */
  function renderInfo(info) {
    try {
      if (typeof info.title === 'string' && info.title) {
        setTitle(info.title);
      } else {
        setTitle('Untitled video');
      }

      // v2 premium header: thumbnail + channel/duration meta line.
      try {
        if (thumbImgEl) {
          if (typeof info.thumbnail === 'string' && info.thumbnail) {
            thumbImgEl.src = info.thumbnail;
            thumbImgEl.hidden = false;
          } else {
            thumbImgEl.hidden = true;
          }
        }
        const bits = [];
        if (typeof info.channel === 'string' && info.channel) bits.push(info.channel);
        if (typeof info.duration === 'number' && info.duration > 0) {
          const total = Math.round(info.duration);
          const h = Math.floor(total / 3600);
          const m = Math.floor((total % 3600) / 60);
          const s = total % 60;
          bits.push(
            h > 0
              ? h + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0')
              : m + ':' + String(s).padStart(2, '0')
          );
        }
        if (metaEl) {
          metaEl.textContent = bits.join('  ·  ');
          metaEl.hidden = bits.length === 0;
        }
      } catch (headErr) {
        warn('header render failed:', headErr);
      }

      videoListEl.textContent = '';
      audioListEl.textContent = '';
      const formats = Array.isArray(info.formats) ? info.formats : [];
      const audio = Array.isArray(info.audio) ? info.audio : [];
      formats.forEach((f) => {
        if (f && typeof f === 'object') {
          videoListEl.appendChild(makeQualityButton(f, 'video'));
        }
      });
      audio.forEach((a) => {
        if (a && typeof a === 'object') {
          audioListEl.appendChild(makeQualityButton(a, 'audio'));
        }
      });
      videoSectionEl.hidden = videoListEl.childElementCount === 0;
      audioSectionEl.hidden = audioListEl.childElementCount === 0;
      if (videoListEl.childElementCount === 0 && audioListEl.childElementCount === 0) {
        showErrorBanner('No downloadable formats were found for this video.');
      } else {
        hideStatus();
      }
      if (filterInputEl && filterInputEl.value) applyQualityFilter();

      // v2: fill the subtitle picker with the video's available tracks.
      // Each item is {lang: <code>, name: <full language name or null>,
      // auto: <bool>} — 'name' falls back to the raw code when null.
      try {
        if (subSelectEl) {
          subSelectEl.textContent = '';
          subSelectEl.appendChild(new Option('None', ''));
          const subs = Array.isArray(info.subtitles) ? info.subtitles : [];
          subs.forEach((track) => {
            if (!track || typeof track.lang !== 'string' || !track.lang) return;
            // Full English language name when the server provides one
            // (may be null for unknown codes); ' (auto)' marks automatic
            // captions. value stays the raw language code.
            const base =
              typeof track.name === 'string' && track.name
                ? track.name
                : track.lang;
            const label = base + (track.auto === true ? ' (auto)' : '');
            subSelectEl.appendChild(new Option(label, track.lang));
          });
          // Preselect the saved/default language when it is offered.
          const wanted = settings.subtitleLang || '';
          subSelectEl.value = wanted;
          if (subSelectEl.value !== wanted) subSelectEl.value = '';
          // Hide the row unless at least one real track was added (guards
          // against a malformed track list leaving a bare 'None' picker).
          subWrapEl.hidden = subSelectEl.options.length <= 1;
          updateSubHint();
        }
      } catch (subErr) {
        warn('subtitle picker render failed:', subErr);
        // Never leave a half-rendered picker (or its hint) visible.
        try {
          if (subWrapEl) subWrapEl.hidden = true;
          if (subHintEl) {
            subHintEl.textContent = '';
            subHintEl.hidden = true;
          }
        } catch (e2) {
          /* ignore */
        }
      }

      // v2.2: FFmpeg install-status banner (info level, not an error).
      try {
        if (ffmpegBannerEl) {
          if (info.ffmpeg === false) {
            ffmpegBannerEl.textContent = info.ffmpeg_fetching
              ? ('FFmpeg is installing automatically' +
                (typeof info.ffmpeg_progress === 'number'
                  ? ' (' + Math.round(info.ffmpeg_progress) + '% done)'
                  : '') +
                ' - MP3 and high-quality video downloads need it. Reopen this panel in a minute.')
              : 'FFmpeg is not installed yet - MP3 and high-quality video downloads need it. The companion app tries to install it automatically; see README to install it manually.';
            ffmpegBannerEl.hidden = false;
          } else {
            ffmpegBannerEl.hidden = true;
          }
        }
      } catch (ffErr) {
        warn('ffmpeg banner render failed:', ffErr);
      }

      // v2.2: show the configured save folder when the server reports it.
      try {
        if (savePathEl) {
          if (typeof info.download_dir === 'string' && info.download_dir) {
            savePathEl.textContent = 'Saving to: ' + info.download_dir;
            savePathEl.hidden = false;
          } else {
            savePathEl.hidden = true;
          }
        }
      } catch (spErr) {
        warn('save path render failed:', spErr);
      }
    } catch (err) {
      warn('renderInfo failed:', err);
    }
  }

  /**
   * Caption-delivery hint under the subtitle picker. Shown only when the
   * video offers at least one track AND a language is selected ('None'
   * hides it). The text depends on the ffmpeg flag of the current info:
   * with ffmpeg the captions are embedded AND saved as a sidecar file,
   * without ffmpeg only the sidecar subtitle file is written. Uses
   * textContent only, so no server-provided string can inject HTML.
   */
  function updateSubHint() {
    try {
      if (!subHintEl || !subSelectEl) return;
      // options[0] is always the 'None' entry — the video offers a track
      // only when the picker holds more than that.
      const hasTracks = subSelectEl.options.length > 1;
      const selected = typeof subSelectEl.value === 'string' ? subSelectEl.value : '';
      if (hasTracks && selected) {
        subHintEl.textContent =
          currentInfo && currentInfo.ffmpeg === true
            ? 'Captions will be embedded into the video and saved as a sidecar file.'
            : 'Captions will be saved as a subtitle file next to the video.';
        subHintEl.hidden = false;
      } else {
        subHintEl.textContent = '';
        subHintEl.hidden = true;
      }
    } catch (err) {
      warn('updateSubHint failed:', err);
    }
  }

  /** v2: hide quality buttons whose label does not match the filter text. */
  function applyQualityFilter() {
    try {
      if (!filterInputEl) return;
      const needle = filterInputEl.value.trim().toLowerCase();
      [videoListEl, audioListEl].forEach((list) => {
        if (!list) return;
        Array.prototype.forEach.call(list.children, (btn) => {
          const label = btn.querySelector('.yqd-quality-label');
          const text = label ? label.textContent.toLowerCase() : '';
          btn.hidden = needle !== '' && text.indexOf(needle) === -1;
        });
      });
    } catch (err) {
      warn('applyQualityFilter failed:', err);
    }
  }

  /* ==================================================================
   * SECTION 9 — Quality buttons & starting downloads
   * ================================================================== */

  /**
   * One quality button: label on the left, spinner (hidden until the button
   * enters its loading state) on the right.
   */
  function makeQualityButton(entry, kind) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'yqd-quality-btn';
    const labelText = kind === 'audio' ? audioLabel(entry) : videoLabel(entry);
    btn.appendChild(el('span', 'yqd-quality-label', labelText));
    btn.appendChild(el('span', 'yqd-spinner'));
    btn.addEventListener('click', () => {
      startDownload(entry, btn, labelText, kind);
    });
    return btn;
  }

  /** Toggle the small spinner state while the job is being started. */
  function setButtonLoading(btn, on) {
    try {
      if (!btn) return;
      btn.disabled = !!on;
      btn.classList.toggle('yqd-loading', !!on);
      btn.setAttribute('aria-busy', on ? 'true' : 'false');
    } catch (err) {
      warn('setButtonLoading failed:', err);
    }
  }

  /**
   * Send START_DOWNLOAD for the chosen format. Never blocks the panel: the
   * button spins while the request is in flight, and the result either adds
   * a progress row or shows the error banner. v2: carries the chosen
   * subtitle language and stores the full request on the job record so the
   * row's Retry button can re-submit it.
   */
  async function startDownload(entry, btn, labelText, kind) {
    try {
      if (!currentVideoId) return;
      setButtonLoading(btn, true);
      const mode = entry.mode || (kind === 'audio' ? 'audio' : 'video');
      const subtitle =
        mode === 'video' && subSelectEl && subSelectEl.value
          ? subSelectEl.value
          : null;
      const res = await sendRuntimeMessage({
        type: 'START_DOWNLOAD',
        url: canonicalUrl(currentVideoId),
        selector: entry.selector,
        mode: mode,
        quality: entry.quality || null,
        title: currentInfo && currentInfo.title ? currentInfo.title : null,
        subtitle: subtitle,
      });
      if (!res) {
        showBackgroundUnreachable();
        return;
      }
      if (!res.ok) {
        if (res.running === false) {
          // v2.4: same friendly one-time-setup guidance as the info path;
          // the silent auto-retry only matters while the panel's info is
          // actually missing (otherwise there is nothing to recover).
          showSetupGuidance();
          if (!currentInfo || infoForVideoId !== currentVideoId) {
            startOfflineAutoRetry();
          }
        } else {
          showErrorBanner(res.error || 'Failed to start the download.');
        }
        return;
      }
      if (typeof res.jobId !== 'string' || !res.jobId) {
        showErrorBanner('Companion app did not return a job id.');
        return;
      }
      hideStatus();
      addJobRow(res.jobId, {
        state: 'queued',
        progress: 0,
        qualityLabel: labelText,
        quality: entry.quality || null,
        mode: mode,
        url: canonicalUrl(currentVideoId),
        selector: entry.selector,
        subtitle: subtitle,
        title: currentInfo && currentInfo.title ? currentInfo.title : null,
      });
    } catch (err) {
      warn('startDownload failed:', err);
      showErrorBanner('Unexpected error while starting the download.');
    } finally {
      setButtonLoading(btn, false);
    }
  }

  /**
   * v2 one-click quick download: fetch formats (cached by the background
   * after the first open) and immediately start the download at the user's
   * default quality/mode — no panel interaction needed. Feedback comes via
   * a toast plus a normal progress row (and the desktop notification).
   */
  async function quickDownload() {
    try {
      if (!currentVideoId || quickBusy) return;
      quickBusy = true;
      if (quickBtnEl) quickBtnEl.classList.add('yqd-loading');

      // Reuse the panel's info when it matches this video; otherwise ask
      // the background (which has its own 10-minute cache).
      let info = currentInfo && infoForVideoId === currentVideoId
        ? currentInfo
        : null;
      if (!info) {
        const res = await sendRuntimeMessage({
          type: 'GET_VIDEO_INFO',
          url: canonicalUrl(currentVideoId),
        });
        if (res && res.ok && res.info && typeof res.info === 'object') {
          info = res.info;
          currentInfo = info;
          infoForVideoId = currentVideoId;
        }
      }
      if (!info) {
        showToast('Could not load video info - open the panel for details.', true);
        return;
      }

      // Pick the entry: default mode + closest-to-default quality.
      const wantAudio = settings.defaultMode === 'audio';
      const candidates = (wantAudio
        ? Array.isArray(info.audio) ? info.audio : []
        : Array.isArray(info.formats) ? info.formats : []
      ).filter((entry) => entry && typeof entry === 'object' && entry.selector);
      if (!candidates.length) {
        showToast('No downloadable format found for this video.', true);
        return;
      }
      let chosen = null;
      if (wantAudio) {
        // Prefer a 320 kbps MP3, then any MP3, then the first entry.
        chosen =
          candidates.find((entry) => /MP3\s*320/i.test(entry.quality || '')) ||
          candidates.find((entry) => /MP3/i.test(entry.quality || '')) ||
          candidates[0];
      } else {
        const wantedHeight = parseInt(String(settings.defaultQuality), 10) || 720;
        chosen =
          candidates.find((entry) => entry.height === wantedHeight) ||
          candidates.find(
            (entry) => typeof entry.height === 'number' && entry.height <= wantedHeight
          ) ||
          candidates[candidates.length - 1]; // lowest quality as last resort
      }

      const labelText = wantAudio ? audioLabel(chosen) : videoLabel(chosen);
      const mode = wantAudio ? 'audio' : 'video';
      const subtitle =
        mode === 'video' && settings.subtitleLang ? settings.subtitleLang : null;
      const res = await sendRuntimeMessage({
        type: 'START_DOWNLOAD',
        url: canonicalUrl(currentVideoId),
        selector: chosen.selector,
        mode: mode,
        quality: chosen.quality || null,
        title: info.title || null,
        subtitle: subtitle,
      });
      if (!res || !res.ok || typeof res.jobId !== 'string') {
        showToast(
          res && res.error ? 'Quick download failed: ' + res.error
                           : 'Quick download failed - open the panel for details.',
          true
        );
        return;
      }
      showToast('Downloading ' + labelText + '...', false);
      addJobRow(res.jobId, {
        state: 'queued',
        progress: 0,
        qualityLabel: labelText,
        quality: chosen.quality || null,
        mode: mode,
        url: canonicalUrl(currentVideoId),
        selector: chosen.selector,
        subtitle: subtitle,
        title: info.title || null,
      });
    } catch (err) {
      warn('quickDownload failed:', err);
      showToast('Quick download failed unexpectedly.', true);
    } finally {
      quickBusy = false;
      if (quickBtnEl) quickBtnEl.classList.remove('yqd-loading');
    }
  }

  /* ==================================================================
   * SECTION 10 — Jobs list (progress rows) + progress handling
   * ================================================================== */

  /**
   * Create (or refresh) a progress row for a job started on this page.
   * Returns the job record or null on failure.
   */
  function addJobRow(jobId, seed) {
    try {
      if (!jobsListEl || !jobsEl) return null;
      const existing = pageJobs.get(jobId);
      if (existing) {
        Object.assign(existing, seed);
        renderJobRow(existing);
        return existing;
      }

      const row = el('div', 'yqd-job-row');
      const top = el('div', 'yqd-job-top');
      const name = el('span', 'yqd-job-name');
      const stateEl = el('span', 'yqd-job-state');
      top.appendChild(name);
      top.appendChild(stateEl);

      const bar = el('div', 'yqd-progress-bar');
      const fill = el('div', 'yqd-progress-fill');
      bar.appendChild(fill);

      const label = el('div', 'yqd-progress-label');
      const meta = el('span', 'yqd-progress-meta');
      const pct = el('span', 'yqd-progress-pct');
      label.appendChild(meta);
      label.appendChild(pct);

      // Optional second muted line — basename of a saved subtitle file
      // (.srt/.vtt), filled in by renderJobRow when job.subtitleFile is set.
      const subfile = el('div', 'yqd-job-subfile');
      subfile.hidden = true;

      // v2: per-row actions - cancel while active, retry after an error.
      const actions = el('div', 'yqd-job-actions');
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'yqd-job-cancel';
      cancelBtn.title = 'Cancel this download';
      cancelBtn.setAttribute('aria-label', 'Cancel this download');
      cancelBtn.innerHTML = CANCEL_SVG;
      cancelBtn.addEventListener('click', () => cancelJob(jobId));
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'yqd-job-retry';
      retryBtn.textContent = 'Retry';
      retryBtn.title = 'Retry this download';
      retryBtn.setAttribute('aria-label', 'Retry this download');
      retryBtn.addEventListener('click', () => retryJob(jobId));
      // v2.2: "Folder" button - reveals where finished files were saved.
      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'yqd-job-open';
      openBtn.textContent = 'Folder';
      openBtn.title = 'Open the downloads folder';
      openBtn.setAttribute('aria-label', 'Open the downloads folder');
      openBtn.addEventListener('click', async () => {
        try {
          const res = await sendRuntimeMessage({ type: 'OPEN_FOLDER' });
          if (res && res.ok) showToast('Opened the downloads folder', false);
          else {
            showToast(
              res && res.error ? res.error : 'Could not open the folder.',
              true
            );
          }
        } catch (err) {
          warn('open folder failed:', err);
        }
      });
      actions.appendChild(cancelBtn);
      actions.appendChild(retryBtn);
      actions.appendChild(openBtn);

      row.appendChild(top);
      row.appendChild(bar);
      row.appendChild(label);
      row.appendChild(subfile);
      row.appendChild(actions);
      jobsListEl.appendChild(row);
      jobsEl.hidden = false;

      const job = Object.assign(
        {
          state: 'queued',
          progress: 0,
          speed: null,
          eta: null,
          filename: null,
          filepath: null,
          title: null,
          error: null,
          qualityLabel: '',
          queuePosition: null,
          els: {
            row: row,
            name: name,
            stateEl: stateEl,
            fill: fill,
            meta: meta,
            pct: pct,
            subfile: subfile,
            cancel: cancelBtn,
            retry: retryBtn,
            open: openBtn,
          },
        },
        seed
      );
      pageJobs.set(jobId, job);
      renderJobRow(job);
      return job;
    } catch (err) {
      warn('addJobRow failed:', err);
      return null;
    }
  }

  /** Paint one job record into its DOM row (state, bar, percent, meta). */
  function renderJobRow(job) {
    try {
      if (!job || !job.els) return;
      const els = job.els;
      const state = job.state;

      els.stateEl.textContent = stateLabel(state);

      const pct = clampProgress(job.progress);
      if (state === 'finished') {
        els.fill.style.width = '100%';
        els.pct.textContent = '100%';
      } else {
        els.fill.style.width = pct + '%';
        els.pct.textContent = Math.round(pct) + '%';
      }

      // Optional metadata line: speed/ETA while downloading, queue position
      // while waiting, error when failed.
      const bits = [];
      if (state === 'queued' && job.queuePosition) {
        bits.push('Queued #' + job.queuePosition);
      }
      if (state === 'downloading' && job.speed) bits.push(String(job.speed));
      if (state === 'downloading' && job.eta) bits.push('ETA ' + job.eta);
      if ((state === 'error' || state === 'cancelled') && job.error) {
        bits.push(String(job.error));
      }
      // v2.2: on finished jobs show exactly where the file was saved.
      if (state === 'finished' && job.filepath) {
        bits.push('Saved to ' + job.filepath);
      }
      els.meta.textContent = bits.join(' · ');

      // When the server saved a subtitle file for this job, show its
      // basename on a second small muted line under the meta row.
      if (els.subfile) {
        const subPath =
          typeof job.subtitleFile === 'string' ? job.subtitleFile : '';
        if (subPath) {
          els.subfile.textContent = 'Subtitles saved: ' + subPath.split('/').pop();
          els.subfile.hidden = false;
        } else {
          els.subfile.textContent = '';
          els.subfile.hidden = true;
        }
      }

      // Row title: filename once known, otherwise the chosen quality label.
      const name =
        job.filename || job.qualityLabel || job.title || job.quality || 'Download';
      els.name.textContent = String(name);

      els.row.classList.toggle('yqd-job-done', state === 'finished');
      els.row.classList.toggle('yqd-job-error', state === 'error');
      els.row.classList.toggle('yqd-job-cancelled', state === 'cancelled');

      // v2 actions: cancel while active, retry after an error.
      if (els.cancel) {
        els.cancel.hidden = state !== 'queued' && state !== 'downloading';
      }
      if (els.retry) {
        // v2.3: cancelled rows may also be retried (the user's exact
        // cancel-then-change-mind flow), same as failed rows.
        els.retry.hidden = state !== 'error' && state !== 'cancelled';
      }
      if (els.open) els.open.hidden = state !== 'finished';

      // The 'Clear finished' pill is visible whenever any tracked row is
      // terminal (renderJobRow is the single paint choke point).
      refreshJobsClearBtn();
    } catch (err) {
      warn('renderJobRow failed:', err);
    }
  }

  /** v2: cancel one job via the background (POST /cancel). */
  async function cancelJob(jobId) {
    try {
      const res = await sendRuntimeMessage({ type: 'CANCEL_JOB', jobId: jobId });
      if (res && res.ok) {
        const job = pageJobs.get(jobId);
        if (job && res.state === 'cancelled') {
          job.state = 'cancelled';
          job.error = job.error || 'Cancelled by user.';
          renderJobRow(job);
        }
      } else {
        showToast(
          res && res.error ? 'Could not cancel: ' + res.error : 'Could not cancel.',
          true
        );
      }
    } catch (err) {
      warn('cancelJob failed:', err);
    }
  }

  /** v2: re-submit a failed job with its original request parameters. */
  async function retryJob(jobId) {
    try {
      const job = pageJobs.get(jobId);
      if (!job) return;
      if (!job.url || !job.selector) {
        showToast('Not enough info to retry this download.', true);
        return;
      }
      const res = await sendRuntimeMessage({
        type: 'START_DOWNLOAD',
        url: job.url,
        selector: job.selector,
        mode: job.mode || 'video',
        quality: job.quality || null,
        title: job.title || null,
        subtitle: job.subtitle || null,
      });
      if (res && res.ok && typeof res.jobId === 'string') {
        addJobRow(res.jobId, {
          state: 'queued',
          progress: 0,
          qualityLabel: job.qualityLabel || job.quality || 'Download',
          quality: job.quality || null,
          mode: job.mode || 'video',
          url: job.url,
          selector: job.selector,
          subtitle: job.subtitle || null,
          title: job.title || null,
        });
        showToast('Retrying download...', false);
      } else {
        showToast(
          res && res.error ? 'Retry failed: ' + res.error : 'Retry failed.',
          true
        );
      }
    } catch (err) {
      warn('retryJob failed:', err);
    }
  }

  /**
   * Merge a progress update (broadcast or poll result) into a page job and
   * repaint its row. Fires a toast exactly once when the job transitions
   * into a terminal state (guards against duplicate toasts when both the
   * broadcast and the poll deliver the same transition).
   */
  function applyJobUpdate(jobId, patch) {
    try {
      const job = pageJobs.get(jobId);
      if (!job) return; // a job started from another tab/page — ignore

      const prevState = job.state;
      const state =
        patch && typeof patch.state === 'string' && patch.state
          ? patch.state
          : prevState;
      job.state = state;
      if (patch && typeof patch.progress === 'number' && isFinite(patch.progress)) {
        job.progress = patch.progress;
      }
      if (patch && typeof patch.speed === 'string' && patch.speed) job.speed = patch.speed;
      if (patch && typeof patch.eta === 'string' && patch.eta) job.eta = patch.eta;
      if (patch && typeof patch.filename === 'string' && patch.filename) {
        job.filename = patch.filename;
      }
      if (patch && typeof patch.filepath === 'string' && patch.filepath) {
        job.filepath = patch.filepath;
      }
      if (patch && typeof patch.title === 'string' && patch.title) job.title = patch.title;
      if (patch && typeof patch.error === 'string' && patch.error) job.error = patch.error;
      if (patch && typeof patch.queuePosition === 'number' && patch.queuePosition > 0) {
        job.queuePosition = patch.queuePosition;
      } else if (
        patch &&
        typeof patch.queue_position === 'number' &&
        patch.queue_position > 0
      ) {
        // GET_JOBS entries use the server's snake_case field name.
        job.queuePosition = patch.queue_position;
      } else {
        job.queuePosition = null;
      }
      // v2: the poller's status payload carries the retry fields too.
      if (patch && typeof patch.url === 'string' && patch.url && !job.url) {
        job.url = patch.url;
      }
      if (patch && typeof patch.selector === 'string' && patch.selector && !job.selector) {
        job.selector = patch.selector;
      }
      if (patch && typeof patch.subtitle === 'string' && patch.subtitle && !job.subtitle) {
        job.subtitle = patch.subtitle;
      }
      // GET_JOBS entries may carry the saved subtitle file path.
      if (patch && typeof patch.subtitle_file === 'string' && patch.subtitle_file) {
        job.subtitleFile = patch.subtitle_file;
      }

      renderJobRow(job);

      if (!isTerminal(prevState) && isTerminal(state)) {
        if (state === 'finished') {
          showToast(
            'Saved to: ' +
              (job.filepath || job.filename || job.title || 'your video') +
              (job.subtitleFile
                ? ' (subtitles: ' + job.subtitleFile.split('/').pop() + ')'
                : ''),
            false
          );
        } else if (state === 'error') {
          showToast('Download failed: ' + (job.error || 'unknown error'), true);
        } else if (state === 'cancelled') {
          showToast('Download cancelled', false);
        }
      }
    } catch (err) {
      warn('applyJobUpdate failed:', err);
    }
  }

  /* ==================================================================
   * Global queue sync (panel queue = the server's FULL queue)
   * ================================================================== */

  /**
   * Map one GET_JOBS entry (server snake_case fields) into the seed shape
   * addJobRow expects. url/selector/mode/subtitle are kept so the row's
   * Retry action can re-submit jobs that were started on another page.
   */
  function jobSeedFromServerJob(job) {
    return {
      state: typeof job.state === 'string' && job.state ? job.state : 'queued',
      progress:
        typeof job.progress === 'number' && isFinite(job.progress)
          ? job.progress
          : 0,
      speed: typeof job.speed === 'string' && job.speed ? job.speed : null,
      eta: typeof job.eta === 'string' && job.eta ? job.eta : null,
      filename:
        typeof job.filename === 'string' && job.filename ? job.filename : null,
      filepath:
        typeof job.filepath === 'string' && job.filepath ? job.filepath : null,
      subtitleFile:
        typeof job.subtitle_file === 'string' && job.subtitle_file
          ? job.subtitle_file
          : null,
      title: typeof job.title === 'string' && job.title ? job.title : null,
      error: typeof job.error === 'string' && job.error ? job.error : null,
      quality:
        typeof job.quality === 'string' && job.quality ? job.quality : null,
      mode: typeof job.mode === 'string' && job.mode ? job.mode : null,
      url: typeof job.url === 'string' && job.url ? job.url : null,
      selector:
        typeof job.selector === 'string' && job.selector ? job.selector : null,
      subtitle:
        typeof job.subtitle === 'string' && job.subtitle ? job.subtitle : null,
      queuePosition:
        typeof job.queue_position === 'number' && job.queue_position > 0
          ? job.queue_position
          : null,
    };
  }

  /**
   * Pull the GLOBAL server queue into the panel via {type:'GET_JOBS'}:
   * every returned job that is not tracked yet gets a row (its cancel /
   * retry / Folder actions keep working through renderJobRow), and jobs
   * already tracked are merged with applyJobUpdate — rows are never
   * duplicated because pageJobs is keyed by job_id. A {cached:true}
   * response (storage.session snapshot while the server is unreachable)
   * is rendered the same as fresh data. Also records which ids the
   * snapshot covered so the poller can skip those rows' GET_STATUS calls.
   */
  async function syncGlobalJobs() {
    if (globalSyncInFlight) return;
    globalSyncInFlight = true;
    try {
      if (!jobsListEl || !jobsEl) return;
      const res = await sendRuntimeMessage({ type: 'GET_JOBS' });
      if (!res || !res.ok || !Array.isArray(res.jobs)) return;
      const covered = new Set();
      res.jobs.forEach((job) => {
        try {
          if (!job || typeof job.job_id !== 'string' || !job.job_id) return;
          covered.add(job.job_id);
          if (pageJobs.has(job.job_id)) {
            applyJobUpdate(job.job_id, job);
          } else {
            addJobRow(job.job_id, jobSeedFromServerJob(job));
          }
        } catch (rowErr) {
          warn('queue row sync failed:', rowErr);
        }
      });
      globalSyncCoveredIds = covered;
      refreshJobsClearBtn();
    } catch (err) {
      warn('syncGlobalJobs failed:', err);
    } finally {
      globalSyncInFlight = false;
    }
  }

  /** Show 'Clear finished' whenever at least one tracked row is terminal. */
  function refreshJobsClearBtn() {
    try {
      if (!jobsClearBtnEl) return;
      let anyTerminal = false;
      pageJobs.forEach((job) => {
        if (job && isTerminal(job.state)) anyTerminal = true;
      });
      jobsClearBtnEl.hidden = !anyTerminal;
    } catch (err) {
      warn('refreshJobsClearBtn failed:', err);
    }
  }

  /**
   * 'Clear finished' click: ask the background to wipe terminal jobs from
   * the server queue ({type:'CLEAR_JOBS'}), then drop every terminal row
   * locally. Non-terminal rows (queued/downloading/processing) stay.
   */
  async function clearFinishedJobs() {
    try {
      const res = await sendRuntimeMessage({ type: 'CLEAR_JOBS' });
      if (!res || !res.ok) {
        showToast(
          res && res.error
            ? 'Could not clear: ' + res.error
            : 'Could not clear finished downloads.',
          true
        );
        return;
      }
      const removedIds = [];
      pageJobs.forEach((job, jobId) => {
        if (job && isTerminal(job.state)) removedIds.push(jobId);
      });
      removedIds.forEach((jobId) => {
        const job = pageJobs.get(jobId);
        if (job && job.els && job.els.row && job.els.row.parentNode) {
          job.els.row.parentNode.removeChild(job.els.row);
        }
        pageJobs.delete(jobId);
      });
      globalSyncCoveredIds = new Set(); // the snapshot ids are now stale
      refreshJobsClearBtn();
      const count =
        typeof res.cleared === 'number' ? res.cleared : removedIds.length;
      showToast(
        'Cleared ' + count + ' finished download' + (count === 1 ? '' : 's'),
        false
      );
    } catch (err) {
      warn('clearFinishedJobs failed:', err);
    }
  }

  /* ==================================================================
   * SECTION 11 — Toasts
   * ================================================================== */

  /** Bottom-center toast; auto-hides after 4 s (spec). */
  function showToast(message, isError) {
    try {
      if (!toastEl) return;
      toastEl.textContent = message;
      toastEl.classList.toggle('yqd-toast-error', !!isError);
      toastEl.hidden = false;
      if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
      }
      toastTimer = setTimeout(() => {
        try {
          toastEl.hidden = true;
        } catch (err) {
          /* ignore */
        }
        toastTimer = null;
      }, TOAST_AUTOHIDE_MS);
    } catch (err) {
      warn('showToast failed:', err);
    }
  }

  /* ==================================================================
   * SECTION 12 — Background broadcasts + fallback status polling
   * ================================================================== */

  /**
   * Receive one-way JOB_UPDATE broadcasts from the background worker and
   * merge them into the page job rows. This listener never responds, so it
   * must NOT return true.
   */
  function attachRuntimeMessageListener() {
    try {
      chrome.runtime.onMessage.addListener((msg) => {
        try {
          if (
            msg &&
            msg.type === 'JOB_UPDATE' &&
            typeof msg.jobId === 'string' &&
            msg.jobId
          ) {
            applyJobUpdate(msg.jobId, msg);
          }
        } catch (err) {
          warn('JOB_UPDATE handling failed:', err);
        }
        // one-way broadcast: no sendResponse, no `return true`
      });
    } catch (err) {
      warn('could not attach runtime message listener:', err);
    }
  }

  /**
   * Poller (1 s). While the panel is open the first half of every tick
   * syncs the whole panel queue from GET_JOBS (the GLOBAL server queue —
   * {cached:true} snapshots are treated like fresh data); rows covered by
   * that snapshot skip their per-job poll. The second half keeps the
   * legacy per-job GET_STATUS fallback for rows the snapshot did not
   * return (covers a broadcast missed while the tab was in the
   * background). Quiet when the panel is closed and this page has no jobs
   * of its own.
   */
  function startStatusPoller() {
    setInterval(async () => {
      try {
        if (panelOpen) {
          // Full-queue refresh every tick while the panel is open.
          await syncGlobalJobs();
        } else if (pageJobs.size === 0) {
          return; // panel closed and nothing of ours is running: stay quiet
        } else {
          globalSyncCoveredIds = new Set(); // no snapshot while closed
        }

        const activeIds = [];
        pageJobs.forEach((job, jobId) => {
          if (!isTerminal(job.state)) activeIds.push(jobId);
        });
        if (activeIds.length === 0) return;
        for (const jobId of activeIds) {
          if (globalSyncCoveredIds.has(jobId)) continue; // snapshot covered
          const res = await sendRuntimeMessage({ type: 'GET_STATUS', jobId });
          if (res && res.ok && res.status && typeof res.status === 'object') {
            applyJobUpdate(jobId, res.status);
          }
          // res === undefined (SW asleep) or ok:false: stay quiet; the next
          // tick and/or a broadcast will catch up.
        }
      } catch (err) {
        warn('status poll failed:', err);
      }
    }, STATUS_POLL_INTERVAL_MS);
  }

  /* ==================================================================
   * SECTION 13 — SPA navigation tracking
   * ================================================================== */

  /**
   * Recompute page state after any navigation:
   *   - refresh FAB/panel visibility,
   *   - when the video id changed: clear panel content and reset the cached
   *     info (the #yqd-root element itself is NEVER removed, and job rows
   *     are kept because those downloads continue in the background).
   */
  function onNav() {
    try {
      const videoId = getVideoId();
      updateVisibility();
      if (videoId !== currentVideoId) {
        currentVideoId = videoId;
        currentInfo = null;
        infoForVideoId = null;
        stopOfflineAutoRetry(); // v2.4: video changed — old retry is stale
        resetPanelContent();
        // If the panel happens to be open, refresh it for the new video.
        if (panelOpen && videoId) maybeLoadInfo();
      }
    } catch (err) {
      warn('onNav failed:', err);
    }
  }

  /** Clear per-video panel content (title, status, quality lists). */
  function resetPanelContent() {
    try {
      if (!panelEl) return;
      if (titleEl) titleEl.textContent = '';
      if (statusEl) {
        statusEl.textContent = '';
        statusEl.hidden = true;
      }
      if (videoListEl) videoListEl.textContent = '';
      if (audioListEl) audioListEl.textContent = '';
      if (videoSectionEl) videoSectionEl.hidden = true;
      if (audioSectionEl) audioSectionEl.hidden = true;
      // v2: reset the premium header and the per-video sections.
      if (thumbImgEl) {
        thumbImgEl.hidden = true;
        thumbImgEl.removeAttribute('src');
      }
      if (metaEl) {
        metaEl.textContent = '';
        metaEl.hidden = true;
      }
      if (subWrapEl) subWrapEl.hidden = true;
      if (subSelectEl) subSelectEl.textContent = '';
      if (subHintEl) {
        subHintEl.textContent = '';
        subHintEl.hidden = true;
      }
      // v2.2: reset the ffmpeg banner and the save-folder line too.
      if (ffmpegBannerEl) {
        ffmpegBannerEl.textContent = '';
        ffmpegBannerEl.hidden = true;
      }
      if (savePathEl) {
        savePathEl.textContent = '';
        savePathEl.hidden = true;
      }
      if (playlistWrapEl) playlistWrapEl.hidden = true;
      if (playlistListEl) playlistListEl.textContent = '';
      if (filterInputEl) filterInputEl.value = '';
      playlistData = null;
      playlistForVideoId = null;
      // Intentionally NOT clearing pageJobs: progress rows stay useful.
    } catch (err) {
      warn('resetPanelContent failed:', err);
    }
  }

  /**
   * Two navigation signals, per spec:
   *   1. YouTube's own 'yt-navigate-finish' event on document,
   *   2. an 800 ms interval comparing location.href (fallback for navigations
   *      that do not fire the event, e.g. some embedded-player transitions).
   */
  function startNavWatchers() {
    try {
      document.addEventListener('yt-navigate-finish', onNav, true);
    } catch (err) {
      warn('could not listen for yt-navigate-finish:', err);
    }
    // Tab-switch restore: when the tab becomes visible again the panel must
    // show the exact same state. SPA navigation may have reset the cached
    // info while the tab was hidden, so reload it when needed.
    document.addEventListener('visibilitychange', () => {
      try {
        if (document.visibilityState !== 'visible') return;
        // Tab-switch restore: recompute button visibility, refresh the
        // global queue so its rows are current, and only reload the video
        // info when the cached info no longer matches this video. The
        // panel itself is never torn down here.
        updateVisibility();
        if (panelOpen) syncGlobalJobs();
        if (panelOpen && currentVideoId && infoForVideoId !== currentVideoId) {
          maybeLoadInfo(); // restore the panel after a reset while hidden
        }
      } catch (err) {
        warn('visibility restore failed:', err);
      }
    });
    lastCheckedUrl = location.href;
    setInterval(() => {
      try {
        if (location.href !== lastCheckedUrl) {
          lastCheckedUrl = location.href;
          onNav();
        }
      } catch (err) {
        warn('nav check failed:', err);
      }
    }, NAV_CHECK_INTERVAL_MS);
  }

  /* ==================================================================
   * SECTION 14 — Boot
   * ================================================================== */

  /**
   * Bootstrap everything once. Retries briefly if document.body is not yet
   * available (defensive; document_idle normally guarantees it).
   */
  function boot() {
    if (booted) return;
    if (!hasChromeApis()) {
      warn('chrome APIs unavailable; content script disabled.');
      return;
    }
    if (!document || !document.body) {
      bootAttempts += 1;
      if (bootAttempts > BOOT_MAX_ATTEMPTS) {
        warn('document.body never appeared; giving up.');
        return;
      }
      setTimeout(boot, BOOT_RETRY_MS);
      return;
    }
    booted = true;
    try {
      buildUi(); // idempotent: removes a stale root of ours, then appends one
      attachRuntimeMessageListener();
      attachStorageListener();
      startNavWatchers();
      startStatusPoller();
      loadSettings(); // async; FAB appears once settings are known
      onNav(); // initial visibility + video id
    } catch (err) {
      warn('boot failed:', err);
    }
  }

  /* --- single top-level entry point, fully guarded ------------------- */
  try {
    boot();
  } catch (err) {
    try {
      console.warn('[YQD] fatal boot error:', err);
    } catch (e2) {
      /* ignore */
    }
  }
})();
