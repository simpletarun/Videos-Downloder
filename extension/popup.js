/**
 * popup.js - UI logic for the YouTube Quality Downloader popup.
 *
 * All communication with the background service worker goes through
 * chrome.runtime.sendMessage using the message protocol defined in
 * CONTRACT.md. The `send()` helper tolerates an undefined response
 * (service worker asleep) by retrying once after 300 ms, and the
 * `sendWithTimeout()` wrapper guarantees the UI never hangs.
 */

'use strict';

/* ------------------------------------------------------------------ */
/* Constants                                                           */
/* ------------------------------------------------------------------ */

/** Watch (/watch?v=...) and Shorts (/shorts/<id>) pages both count as
 *  "a downloadable YouTube page is open". */
const VIDEO_URL_RE = /^https:\/\/www\.youtube\.com\/(watch\?|shorts\/)/;

/** Max time (ms) to wait for a background response before giving up. */
const DEFAULT_TIMEOUT_MS = 15000;
const VIDEO_INFO_TIMEOUT_MS = 20000; // yt-dlp can be slow on weak connections

/**
 * Retry delays for an undefined sendMessage response (service worker was
 * asleep/restarting). v2.1: two retries with growing delays instead of one.
 */
const RETRY_DELAYS_MS = [300, 1000];

/** How long the "Download started" toast stays on screen. */
const TOAST_MS = 2500;

/**
 * Debounce (ms) for persisting the batch textarea to chrome.storage.session.
 * v2.2: switching tabs closes the popup; when the user comes back the exact
 * same text must still be there.
 */
const BATCH_PERSIST_DEBOUNCE_MS = 500;

/**
 * v2.4: while the companion server is offline, startServerWatch() probes
 * PING_SERVER at this cadence and recovers the UI on the first success.
 * The client-side probe timeout is deliberately shorter than one interval
 * so a hung tick can never run into the next one.
 */
const SERVER_WATCH_INTERVAL_MS = 5000;
const SERVER_WATCH_TIMEOUT_MS = 4000;

/* ------------------------------------------------------------------ */
/* Tiny DOM + timing helpers                                           */
/* ------------------------------------------------------------------ */

function $(id) {
  return document.getElementById(id);
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/* ------------------------------------------------------------------ */
/* Messaging helpers (implements the CONTRACT.md retry rule)           */
/* ------------------------------------------------------------------ */

/**
 * Single sendMessage attempt. Resolves with the response object, or with
 * `undefined` when there was no response (service worker asleep / the
 * listener did not call sendResponse) or the message channel errored.
 */
function sendOnce(message) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (value) => {
      if (!settled) {
        settled = true;
        resolve(value);
      }
    };
    try {
      chrome.runtime.sendMessage(message, (response) => {
        // Reading chrome.runtime.lastError here marks it as "checked"
        // and prevents "Unchecked runtime.lastError" console noise.
        if (chrome.runtime.lastError || response === undefined) {
          done(undefined);
        } else {
          done(response);
        }
      });
    } catch (err) {
      // Extension context invalidated (e.g. the extension was reloaded).
      done(undefined);
    }
  });
}

/**
 * Send a message to the background service worker. If the response is
 * undefined (service worker asleep/restarting), retry after each delay in
 * RETRY_DELAYS_MS before giving up with an explicit error object so callers
 * can always read `res.ok` / `res.error`.
 */
async function send(message) {
  for (let attempt = 0; attempt <= RETRY_DELAYS_MS.length; attempt++) {
    const res = await sendOnce(message);
    if (res !== undefined) return res;
    if (attempt < RETRY_DELAYS_MS.length) {
      await delay(RETRY_DELAYS_MS[attempt]);
    }
  }
  return { ok: false, error: 'Extension background not responding - reload the extension.' };
}

/**
 * send() plus a hard timeout so the UI never hangs on a slow response.
 * Resolves with an error-shaped object when the timeout fires first.
 * Defaults to 15000 ms; GET_VIDEO_INFO uses 20000 ms.
 */
function sendWithTimeout(message, timeoutMs = DEFAULT_TIMEOUT_MS) {
  let timer;
  const timeoutPromise = new Promise((resolve) => {
    timer = setTimeout(() => {
      resolve({
        ok: false,
        error: 'Request timed out after ' + Math.round(timeoutMs / 1000) + 's.',
      });
    }, timeoutMs);
  });
  return Promise.race([send(message), timeoutPromise]).finally(() => clearTimeout(timer));
}

/* ------------------------------------------------------------------ */
/* Popup state                                                         */
/* ------------------------------------------------------------------ */

const state = {
  serverRunning: null,  // true / false / null while still checking
  canonicalUrl: null,   // normalized watch URL of the active tab's video
  info: null,           // GET_VIDEO_INFO payload for the current video
  startInFlight: false, // a START_DOWNLOAD request is currently pending
  ffmpeg: false,        // server-side ffmpeg availability (from /health)
  downloadDir: null,    // v2.2: resolved save folder (health.downloads_dir)
  ffmpegStatus: null,   // v2.2: 'unknown'|'ready'|'missing'|'fetching'|'failed'|'disabled'
  ffmpegProgress: null, // v2.2: install progress percent while 'fetching'
  queue: [],            // v2: server jobs (GET /jobs) for the queue view
  settings: { subtitleLang: '' }, // v2: saved settings (subtitle default)
};

let toastTimer = null;    // hides the toast
let pollInFlight = false; // guards against overlapping GET_STATUS polls
let batchSaveTimer = null; // v2.2: debounced batch-textarea persistence
let serverWatchTimer = null; // v2.4: offline auto-recovery watch (single timer)

/* ------------------------------------------------------------------ */
/* Formatters                                                          */
/* ------------------------------------------------------------------ */

/**
 * Format seconds as mm:ss (or h:mm:ss for videos of an hour or more).
 * Returns '' for missing/invalid input.
 */
function formatDuration(totalSeconds) {
  const sec = Number(totalSeconds);
  if (!Number.isFinite(sec) || sec <= 0) return '';
  let s = Math.round(sec);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  s = s % 60;
  const two = (n) => String(n).padStart(2, '0');
  return h > 0 ? h + ':' + two(m) + ':' + two(s) : two(m) + ':' + two(s);
}

/**
 * Relative time for a unix timestamp in seconds, e.g. "2 min ago".
 * Falls back to a locale date for anything older than a week.
 */
function formatRelativeTime(unixSeconds) {
  const ts = Number(unixSeconds);
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const diffMin = Math.floor((Date.now() - ts * 1000) / 60000);
  if (diffMin < 1) return 'just now';
  if (diffMin < 60) return diffMin + ' min ago';
  const hours = Math.floor(diffMin / 60);
  if (hours < 24) return hours === 1 ? '1 hour ago' : hours + ' hours ago';
  const days = Math.floor(hours / 24);
  if (days < 7) return days === 1 ? '1 day ago' : days + ' days ago';
  return new Date(ts * 1000).toLocaleDateString();
}

/* Static inline SVG strings (constants only - never user data). */
const CHECK_SVG =
  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
  'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<polyline points="20 6 9 17 4 12"/></svg>';
const CROSS_SVG =
  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
  'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>';

/* ------------------------------------------------------------------ */
/* v2.4: one-time-setup card (server offline)                          */
/* ------------------------------------------------------------------ */

/**
 * Detect the user's OS once and return the installer file the user must
 * double-click for the one-time autostart setup. Windows is the safe
 * default when the platform string cannot be recognised.
 */
function osInstallFile() {
  let platform = '';
  try {
    platform =
      (navigator.userAgentData && navigator.userAgentData.platform) ||
      navigator.platform ||
      '';
  } catch (err) {
    platform = '';
  }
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
  return 'INSTALL_WINDOWS.bat';
}

/* ------------------------------------------------------------------ */
/* Popup state rendering helpers                                       */
/* ------------------------------------------------------------------ */

/** Update the header status dot + label. */
function setServerStatus(running) {
  state.serverRunning = running;
  $('statusDot').classList.toggle('green', running);
  $('statusDot').classList.toggle('red', !running);
  $('statusLabel').textContent = running ? 'Connected' : 'Offline';
}

/**
 * Show / hide the one-time-setup card (v2.4: replaces the old offline
 * banner). Showing the card also arms the background auto-recovery watch;
 * the guard inside startServerWatch() keeps repeated offline discoveries
 * (every 1.2 s queue poll, every ping, every failed action) from stacking
 * duplicate intervals.
 */
function setOfflineVisible(show) {
  $('setupCard').classList.toggle('hidden', !show);
  if (show) startServerWatch();
}

/**
 * v2.4: while the companion server is offline, probe PING_SERVER every 5 s
 * in the background. On the first success the setup card is replaced by the
 * fully working UI (queue, history, video info) plus a recovery toast -
 * no page reload needed. A single module-level timer guarantees the watch
 * is never stacked; a tick that was superseded/stopped while its ping was
 * in flight bails out via the timer-identity check.
 */
function startServerWatch() {
  if (serverWatchTimer !== null) return; // already watching - never stack
  const status = $('setupStatus');
  if (status) {
    status.textContent =
      'Checking automatically every ' +
      Math.round(SERVER_WATCH_INTERVAL_MS / 1000) +
      ' seconds...';
  }
  serverWatchTimer = setInterval(async () => {
    const myWatchId = serverWatchTimer; // identity of THIS watch instance
    try {
      const res = await sendWithTimeout(
        { type: 'PING_SERVER' },
        SERVER_WATCH_TIMEOUT_MS
      );
      if (serverWatchTimer !== myWatchId) return; // stopped/superseded meanwhile
      if (res && res.ok && res.running) {
        stopServerWatch();
        await onServerRecovered();
      }
    } catch (err) {
      /* the probe itself must never throw */
    }
  }, SERVER_WATCH_INTERVAL_MS);
}

/** v2.4: stop the offline auto-recovery watch (idempotent). */
function stopServerWatch() {
  if (serverWatchTimer !== null) {
    clearInterval(serverWatchTimer);
    serverWatchTimer = null;
  }
}

/**
 * v2.4: single recovery path used by BOTH the 5 s watch and the card's
 * 'Check again' button: refresh status + health (which hides the card),
 * toast, and refresh every server-backed section so the popup recovers
 * by itself without a reload.
 */
async function onServerRecovered() {
  stopServerWatch();
  await checkServer(); // hides the card + updates dot/health/save path
  showToast('Companion app is back online');
  refreshQueue();
  loadHistory();
  if (state.canonicalUrl) {
    await loadVideoInfo();
  }
}

function showQualitySection() {
  $('qualitySection').classList.remove('hidden');
}

function hideQualitySection() {
  $('qualitySection').classList.add('hidden');
}

/**
 * v2.2: show the resolved save folder ("Saving to: ...") in the footer,
 * next to the Open folder button. Hidden while the server is offline or the
 * folder is unknown; long paths are ellipsized by CSS and kept as tooltip.
 */
function renderSavePath() {
  const el = $('savePath');
  if (state.serverRunning && state.downloadDir) {
    el.textContent = 'Saving to: ' + state.downloadDir;
    el.title = state.downloadDir;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

/**
 * v2.2: single place that renders the FFmpeg status hint, which sits next
 * to the audio options whose availability depends on ffmpeg. Only the
 * fetching / failed / disabled states surface a hint; ready/missing stay
 * quiet. Called after every /health refresh (no duplication).
 */
function renderFfmpegHint() {
  const el = $('ffmpegHint');
  let text = '';
  if (state.serverRunning && state.ffmpegStatus === 'fetching') {
    const pct = state.ffmpegProgress == null
      ? '...'
      : Math.round(state.ffmpegProgress);
    text = 'FFmpeg installing (' + pct + '%)...';
  } else if (state.serverRunning && state.ffmpegStatus === 'failed') {
    text = 'FFmpeg auto-install failed - see README';
  } else if (state.serverRunning && state.ffmpegStatus === 'disabled') {
    text = 'FFmpeg not installed (auto-install disabled)';
  }
  if (text) {
    el.textContent = text;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

/* --- video card states (skeleton / hint / error / info) --- */

function showVideoLoading() {
  $('videoLoading').classList.remove('hidden');
  $('videoHint').classList.add('hidden');
  $('videoError').classList.add('hidden');
  $('videoInfo').classList.add('hidden');
}

function showVideoHint() {
  $('videoLoading').classList.add('hidden');
  $('videoInfo').classList.add('hidden');
  $('videoError').classList.add('hidden');
  $('videoHint').classList.remove('hidden');
}

function showVideoError(message) {
  $('videoLoading').classList.add('hidden');
  $('videoHint').classList.add('hidden');
  $('videoInfo').classList.add('hidden');
  const el = $('videoError');
  el.textContent = message;
  el.classList.remove('hidden');
}

function renderVideoInfo(info) {
  const thumb = $('videoThumb');
  if (info.thumbnail) {
    thumb.classList.remove('hidden');
    thumb.src = info.thumbnail;
    // If the thumbnail cannot load, just hide it (title still shows).
    thumb.onerror = () => thumb.classList.add('hidden');
  } else {
    thumb.classList.add('hidden');
  }

  const titleEl = $('videoTitle');
  titleEl.textContent = info.title || 'Untitled video';
  titleEl.title = info.title || '';

  const channelEl = $('videoChannel');
  if (info.channel) {
    channelEl.textContent = info.channel;
    channelEl.classList.remove('hidden');
  } else {
    channelEl.classList.add('hidden');
  }

  const durEl = $('videoDuration');
  const dur = formatDuration(info.duration);
  if (dur) {
    durEl.textContent = dur;
    durEl.classList.remove('hidden');
  } else {
    durEl.classList.add('hidden');
  }

  // Swap skeleton -> rendered info.
  $('videoLoading').classList.add('hidden');
  $('videoHint').classList.add('hidden');
  $('videoError').classList.add('hidden');
  $('videoInfo').classList.remove('hidden');
}

/* --- toast + inline error banner --- */

function showToast(text) {
  const toast = $('toast');
  toast.textContent = text;
  toast.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.add('hidden'), TOAST_MS);
}

function showErrorBanner(message) {
  $('errorText').textContent = message;
  $('errorBanner').classList.remove('hidden');
}

function clearErrorBanner() {
  $('errorBanner').classList.add('hidden');
}

/* ------------------------------------------------------------------ */
/* Startup flow                                                        */
/* ------------------------------------------------------------------ */

async function init() {
  wireStaticHandlers();
  await restoreBatchState(); // v2.2: batch textarea + quality select restore
  await loadSettings();
  await resolveActiveTab(); // decides hint vs. canonical watch URL
  await checkServer();      // ping + status dot + one-time-setup card
  if (state.serverRunning && state.canonicalUrl) {
    await loadVideoInfo();
  } else if (state.serverRunning === false && state.canonicalUrl) {
    // Server is offline: skip the pointless fetch, setup card explains why.
    showVideoError('Video info is unavailable while the companion app is offline.');
  }
  loadHistory();
  refreshQueue();
  // v2: poll the server-side queue every 1.2 s while the popup is open.
  // This shows jobs from every tab/window, not just this popup session.
  setInterval(refreshQueue, 1200);
  // v2.4: inject the OS-specific installer file name into the setup card.
  const setupFile = $('setupFileName');
  if (setupFile) setupFile.textContent = osInstallFile();
  // v2.4: stop the offline watch when the popup goes away. The popup
  // document's destruction already kills its intervals; the explicit
  // clear keeps things tidy if the page is bfcached instead of destroyed.
  window.addEventListener('pagehide', stopServerWatch, { once: true });
}

/** v2: load the saved settings once (subtitle language default). */
async function loadSettings() {
  const res = await send({ type: 'GET_SETTINGS' });
  if (res && res.ok && res.settings && typeof res.settings === 'object') {
    state.settings = Object.assign({}, state.settings, res.settings);
  }
}

/** Wire all static button handlers once. */
function wireStaticHandlers() {
  // v2.4: 'Check again' on the one-time-setup card - immediate ping plus
  // the full recovery path on success; otherwise the 5 s watch continues.
  $('setupRetryBtn').addEventListener('click', async () => {
    const btn = $('setupRetryBtn');
    btn.disabled = true;
    const status = $('setupStatus');
    if (status) status.textContent = 'Checking now...';
    const running = await checkServer();
    btn.disabled = false;
    if (running) {
      await onServerRecovered();
    } else {
      startServerWatch(); // keep probing in the background
    }
  });

  $('errorClose').addEventListener('click', clearErrorBanner);

  $('refreshHistoryBtn').addEventListener('click', loadHistory);

  // v2.3: "Clear" button in the Download queue header - sends CLEAR_JOBS
  // (POST /jobs/clear), which removes finished/error/cancelled rows from the
  // server queue view; active and queued jobs are untouched.
  $('clearJobsBtn').addEventListener('click', async () => {
    const res = await send({ type: 'CLEAR_JOBS' });
    if (res && res.ok) {
      showToast('Cleared ' + (res.cleared || 0) + ' finished download(s)');
      refreshQueue();
    } else {
      showErrorBanner((res && res.error) || 'Could not clear the queue.');
    }
  });

  // v2: batch (multi-URL) download.
  $('batchBtn').addEventListener('click', startBatchDownload);

  // v2.2: persist the batch textarea (debounced) so switching tabs, which
  // closes the popup, still restores the exact same text on return.
  // v2.5: the same listener also drives the live "Detected N link(s)"
  // counter, which runs on every keystroke (persistence stays debounced).
  $('batchUrls').addEventListener('input', () => {
    updateBatchDetect();
    clearTimeout(batchSaveTimer);
    batchSaveTimer = setTimeout(async () => {
      try {
        await chrome.storage.session.set({ yqd_batch_urls: $('batchUrls').value });
      } catch (e) {
        // chrome.storage.session missing on ancient Chrome - ignore.
      }
    }, BATCH_PERSIST_DEBOUNCE_MS);
  });

  // v2.2: the batch quality choice is per-open state too.
  $('batchQuality').addEventListener('change', persistBatchQuality);

  // Footer: open the companion app's downloads folder via the background.
  $('openFolderBtn').addEventListener('click', async () => {
    const res = await send({ type: 'OPEN_FOLDER' });
    if (!res || !res.ok) {
      showErrorBanner((res && res.error) || 'Could not open the downloads folder.');
    }
  });

  // Footer gear icon: open the options page (preferred API, with fallback).
  $('optionsBtn').addEventListener('click', () => {
    if (typeof chrome.runtime.openOptionsPage === 'function') {
      chrome.runtime.openOptionsPage();
    } else {
      chrome.tabs.create({ url: 'options.html' });
    }
  });
}

/**
 * Look at the active tab. If it is a YouTube watch page or a Shorts page,
 * remember the canonical URL (https://www.youtube.com/watch?v=<videoId>).
 * Otherwise show the "open a video" hint and hide the quality grid.
 */
async function resolveActiveTab() {
  let tab = null;
  try {
    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    tab = tabs && tabs[0];
  } catch (err) {
    tab = null;
  }

  const url = tab && typeof tab.url === 'string' ? tab.url : '';
  if (VIDEO_URL_RE.test(url)) {
    try {
      const parsed = new URL(url);
      // Watch pages carry the id in ?v=, Shorts pages in /shorts/<id>.
      let videoId = parsed.searchParams.get('v');
      if (!videoId) {
        const m = parsed.pathname.match(/^\/shorts\/([A-Za-z0-9_-]{11})/);
        videoId = m ? m[1] : null;
      }
      if (videoId) {
        // Both forms are normalised to the canonical watch URL, which
        // yt-dlp handles for regular videos and Shorts alike.
        state.canonicalUrl = 'https://www.youtube.com/watch?v=' + videoId;
      }
    } catch (err) {
      // Malformed URL -> treat like a non-YouTube page.
    }
  }

  if (!state.canonicalUrl) {
    showVideoHint();
    hideQualitySection();
  }
}

/**
 * Ping the companion server via the background worker and update all
 * offline-related UI (status dot, banner, quality grid visibility).
 */
async function checkServer() {
  const res = await sendWithTimeout({ type: 'PING_SERVER' });
  const running = !!(res && res.ok && res.running);
  setServerStatus(running);
  setOfflineVisible(!running);
  if (!running) hideQualitySection();
  if (running && res.health && typeof res.health === 'object') {
    state.ffmpeg = !!res.health.ffmpeg;
    // v2.2: richer health fields (defaults kept when the server omits them).
    state.downloadDir = (res.health && res.health.downloads_dir) || null;
    state.ffmpegStatus = (res.health && res.health.ffmpeg_status) || null;
    state.ffmpegProgress = (res.health && res.health.ffmpeg_progress) || null;
  }
  renderSavePath();
  renderFfmpegHint();
  return running;
}

/**
 * Fetch video info for the canonical URL and render the video card and
 * the quality grid. The grid stays hidden while loading and on failure.
 */
async function loadVideoInfo() {
  showVideoLoading();
  hideQualitySection();

  const res = await sendWithTimeout(
    { type: 'GET_VIDEO_INFO', url: state.canonicalUrl },
    VIDEO_INFO_TIMEOUT_MS
  );

  // Per spec: GET_VIDEO_INFO may report running === false -> offline mode.
  if (res && res.running === false) {
    setServerStatus(false);
    setOfflineVisible(true);
    showVideoError('Video info is unavailable while the companion app is offline.');
    hideQualitySection();
    return;
  }

  if (res && res.ok && res.info) {
    state.info = res.info;
    renderVideoInfo(res.info);
    renderQualityGrid(res.info);
    showQualitySection();
  } else {
    showVideoError((res && res.error) || 'Could not load video info.');
    hideQualitySection();
  }
}

/* ------------------------------------------------------------------ */
/* Quality grid                                                        */
/* ------------------------------------------------------------------ */

/** Build the grid from info.formats (video) and info.audio (audio). */
function renderQualityGrid(info) {
  const grid = $('qualityGrid');
  grid.textContent = '';

  const videoEntries = Array.isArray(info.formats) ? info.formats : [];
  const audioEntries = Array.isArray(info.audio) ? info.audio : [];

  if (videoEntries.length === 0 && audioEntries.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'grid-empty';
    empty.textContent = 'No downloadable formats found for this video.';
    grid.appendChild(empty);
    return;
  }

  if (videoEntries.length > 0) {
    grid.appendChild(gridLabel('Video'));
    videoEntries.forEach((entry) => grid.appendChild(buildQualityButton(entry, 'video')));
  }
  if (audioEntries.length > 0) {
    grid.appendChild(gridLabel('Audio'));
    audioEntries.forEach((entry) => grid.appendChild(buildQualityButton(entry, 'audio')));
  }

  setGridEnabled(true); // rendered -> clickable again
}

function gridLabel(text) {
  const el = document.createElement('div');
  el.className = 'grid-label';
  el.textContent = text;
  return el;
}

/**
 * Format a size given in megabytes the way the quality grid shows it:
 * 184.2 => "184 MB", 3.1 => "3.1 MB", 1234 => "1.21 GB". Null when missing.
 */
function formatSizeMb(mb) {
  const n = Number(mb);
  if (!Number.isFinite(n) || n <= 0) return null;
  if (n >= 1024) {
    return (n / 1024).toFixed(2).replace(/\.?0+$/, '') + ' GB';
  }
  if (n >= 10) return String(Math.round(n)) + ' MB';
  return n.toFixed(1) + ' MB';
}

/**
 * One quality button.
 *  - video: label "<quality>", sublabel "MP4 - 30fps - 184 MB" / "MP4 - ≈ 184 MB"
 *    (v2.1: the server always estimates sizes from the bitrate when the
 *    client omits exact ones, so 'size n/a' only remains for live streams).
 *  - audio: label "<quality>", sublabel "MP3 - 12.5 MB" (v2.1: estimated for
 *    the OUTPUT bitrate, so MP3 320 > MP3 192 > MP3 128).
 *  - title attribute = the exact yt-dlp selector used for the download.
 */
function buildQualityButton(entry, kind) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'quality-btn' + (kind === 'audio' ? ' audio' : '');
  btn.title = entry.selector;
  btn.disabled = true; // enabled by setGridEnabled() after the grid renders

  const label = document.createElement('span');
  label.className = 'q-label';
  label.textContent = String(entry.quality);

  const sizeText = formatSizeMb(entry.filesize_mb);
  const sizePart = sizeText
    ? (entry.size_estimated ? '\u2248 ' : '') + sizeText
    : 'size n/a'; // live streams have no duration to estimate from
  const sub = document.createElement('span');
  sub.className = 'q-sub';
  sub.textContent = kind === 'video'
    ? entry.ext.toUpperCase() +
      ' - ' +
      (entry.fps > 1 ? entry.fps + 'fps - ' : '') +
      sizePart
    : entry.ext.toUpperCase() +
      (sizeText ? ' - ' + (entry.size_estimated ? '\u2248 ' : '') + sizeText : '');

  btn.appendChild(label);
  btn.appendChild(sub);
  btn.addEventListener('click', () => startDownload(entry));
  return btn;
}

/** Enable/disable every quality button (while loading or starting). */
function setGridEnabled(enabled) {
  const grid = $('qualityGrid');
  grid.classList.toggle('disabled', !enabled);
  grid.querySelectorAll('button').forEach((b) => {
    b.disabled = !enabled;
  });
}

/**
 * START_DOWNLOAD for the clicked entry. On success: toast + track the
 * new job in the active downloads section. On failure: inline error.
 */
async function startDownload(entry) {
  if (!state.info || !state.canonicalUrl || state.startInFlight) return;

  clearErrorBanner();
  state.startInFlight = true;
  setGridEnabled(false); // grid disabled while a start is in flight

  const res = await sendWithTimeout({
    type: 'START_DOWNLOAD',
    url: state.canonicalUrl,
    selector: entry.selector,
    mode: entry.mode,
    quality: entry.quality,
    title: state.info.title,
    subtitle:
      entry.mode === 'video' && state.settings.subtitleLang
        ? state.settings.subtitleLang
        : null,
  });

  state.startInFlight = false;
  setGridEnabled(true);

  if (res && res.ok && res.jobId) {
    showToast('Download started');
    refreshQueue(); // the server queue picks the new job up
  } else {
    showErrorBanner((res && res.error) || 'Could not start the download.');
  }
}

/* ------------------------------------------------------------------ */
/* v2.5: batch (multi-URL) downloads with link auto-detection          */
/* ------------------------------------------------------------------ */

/**
 * v2.5: scan ARBITRARY pasted text and extract every YouTube link.
 *
 * Handles links separated by anything (commas, spaces, newlines, prose) and
 * even links glued together with no separator at all
 * ("https://youtu.be/ABChttps://youtu.be/XYZ" - seen in real server logs):
 * the text is first split before every embedded "http(s)://" so glued URLs
 * come apart cleanly, then each chunk is scanned for YouTube URLs of the
 * watch / youtu.be / shorts / live / embed / playlist forms.
 *
 * Every match is normalised: the 11-char video id is extracted and rebuilt
 * into the canonical watch URL (a list= param is dropped, same behaviour as
 * the single-video panel); a link that carries a list= param but no video
 * id becomes the canonical playlist URL. Junk params (si, t, start, index,
 * pp, feature) disappear because the URL is rebuilt from the ids alone.
 *
 * Pure function: returns the de-duplicated array of canonical URLs in paste
 * order (first occurrence wins; may be empty). The number of duplicate
 * links that were ignored rides along as `result.duplicates` for the live
 * "Detected N link(s)" counter - the array itself stays a plain array of
 * URL strings, so JSON/structured-clone consumers only ever see the URLs.
 */
function extractYouTubeUrls(text) {
  // Split before every embedded scheme so glued URLs separate cleanly
  // ("...be/ABChttps://youtu.be/XYZ" -> two chunks). The lookahead only
  // inserts boundaries; it never removes characters.
  const chunks = String(text || '').split(/(?=https?:\/\/)/i);
  const linkRe =
    /(?:https?:\/\/)?(?:www\.)?(?:youtube\.com\/[A-Za-z0-9_\/?=&.#%-]+|youtu\.be\/[A-Za-z0-9_?=&%-]+)/gi;

  const urls = [];
  const seenVideos = new Set();
  const seenLists = new Set();
  let duplicates = 0;

  chunks.forEach((chunk) => {
    // String.match with a /g regex returns every match (lastIndex ignored).
    const found = chunk.match(linkRe);
    if (!found) return;
    found.forEach((raw) => {
      // 11-char video id from watch ?v=..., youtu.be/<id> or
      // /shorts|live|embed/<id>. The host/path words are case-insensitive;
      // the captured id keeps its exact case. Taking exactly 11 chars also
      // discards letters glued to the end of a truncated match.
      const vMatch = raw.match(/[?&]v=([A-Za-z0-9_-]{11})/i);
      const idMatch = raw.match(/youtu\.be\/([A-Za-z0-9_-]{11})/i) ||
        raw.match(/\/(?:shorts|live|embed)\/([A-Za-z0-9_-]{11})/i);
      const videoId = vMatch ? vMatch[1] : (idMatch ? idMatch[1] : null);
      // A video always wins over its list= param; a playlist-only link
      // (list= without any video id) keeps the playlist form.
      const listMatch = videoId ? null : raw.match(/[?&]list=([A-Za-z0-9_-]+)/i);

      if (videoId) {
        if (seenVideos.has(videoId)) {
          duplicates++;
          return;
        }
        seenVideos.add(videoId);
        urls.push('https://www.youtube.com/watch?v=' + videoId);
      } else if (listMatch) {
        if (seenLists.has(listMatch[1])) {
          duplicates++;
          return;
        }
        seenLists.add(listMatch[1]);
        urls.push('https://www.youtube.com/playlist?list=' + listMatch[1]);
      }
      // No 11-char id and no list id -> prose fragment, not a link: dropped.
    });
  });

  urls.duplicates = duplicates;
  return urls;
}

/**
 * Queue every YouTube link found in the textarea via START_BATCH at the
 * chosen quality. v2.5: the URLs come from extractYouTubeUrls(), which
 * auto-detects YouTube links anywhere in the pasted text, normalises them
 * to canonical watch/playlist URLs and de-duplicates them. The selector is
 * built locally from the server's ffmpeg flag; the server re-checks and
 * sanitises it anyway.
 */
async function startBatchDownload() {
  const textarea = $('batchUrls');
  const quality = $('batchQuality').value;
  const isAudio = quality.toUpperCase().indexOf('MP3') !== -1;
  const urls = extractYouTubeUrls(textarea.value);

  if (urls.length === 0) {
    showErrorBanner('No YouTube links detected - paste one or more YouTube URLs.');
    return;
  }
  if (urls.length > 50) {
    showErrorBanner('A batch is limited to 50 links (' + urls.length + ' detected).');
    return;
  }

  const height = parseInt(quality, 10) || 720;
  const selector = isAudio
    ? 'bestaudio'
    : (state.ffmpeg
      ? 'bestvideo[height<=' + height + ']+bestaudio/best[height<=' + height + ']'
      : 'best[height<=' + height + ']/best');

  const btn = $('batchBtn');
  btn.disabled = true;
  const oldLabel = btn.textContent;
  btn.textContent = 'Queuing ' + urls.length + '...';
  clearErrorBanner();
  try {
    const res = await sendWithTimeout({
      type: 'START_BATCH',
      urls: urls,
      selector: selector,
      mode: isAudio ? 'audio' : 'video',
      quality: quality,
      title: null,
    });
    if (res && res.ok) {
      showToast('Queued ' + (res.count || urls.length) + ' download(s)');
      textarea.value = '';
      // v2.2: keep the persisted copy in sync with the cleared textarea.
      try {
        await chrome.storage.session.set({ yqd_batch_urls: '' });
      } catch (e) {
        // chrome.storage.session missing on ancient Chrome - ignore.
      }
      // v2.5: the textarea is empty again - hide the detection counter.
      updateBatchDetect();
      refreshQueue();
    } else {
      showErrorBanner((res && res.error) || 'Could not queue the batch.');
    }
  } finally {
    btn.disabled = false;
    btn.textContent = oldLabel;
  }
}

/**
 * v2.5: live batch feedback. Runs the extractor on the current textarea
 * content and shows how many YouTube links were detected (plus how many
 * duplicates were ignored). No links -> empty + hidden counter. textContent
 * only, so pasted URLs can never inject markup.
 */
function updateBatchDetect() {
  const el = $('batchDetect');
  if (!el) return; // counter element missing (older popup.html) - ignore
  const found = extractYouTubeUrls($('batchUrls').value);
  const dupes = found.duplicates || 0;
  if (found.length === 0) {
    el.textContent = '';
    el.classList.add('hidden');
    return;
  }
  el.textContent = 'Detected ' + found.length + ' link(s)' +
    (dupes > 0 ? ' (' + dupes + ' duplicate(s) ignored)' : '');
  el.classList.remove('hidden');
}

/**
 * v2.2: restore the batch textarea and quality select from
 * chrome.storage.session (popup state survives tab switches, which close
 * the popup). Tolerates Chrome builds without storage.session.
 */
async function restoreBatchState() {
  try {
    const got = await chrome.storage.session.get(['yqd_batch_urls', 'yqd_popup_sel']);
    if (got && typeof got.yqd_batch_urls === 'string') {
      $('batchUrls').value = got.yqd_batch_urls;
    }
    const sel = got && got.yqd_popup_sel;
    const select = $('batchQuality');
    if (sel && typeof sel.batchQuality === 'string' &&
        Array.from(select.options).some((opt) => opt.value === sel.batchQuality)) {
      select.value = sel.batchQuality;
    }
  } catch (e) {
    // chrome.storage.session unavailable - defaults stay.
  }
  // v2.5: show the live detection count for the restored text (once on open).
  updateBatchDetect();
}

/** v2.2: persist the batch quality select under yqd_popup_sel. */
async function persistBatchQuality() {
  try {
    await chrome.storage.session.set({
      yqd_popup_sel: { batchQuality: $('batchQuality').value },
    });
  } catch (e) {
    // chrome.storage.session unavailable - ignore.
  }
}

/* ------------------------------------------------------------------ */
/* v2: server-backed download queue (GET /jobs + cancel + retry)        */
/* ------------------------------------------------------------------ */

/** Fetch the server's job list and repaint the queue section. */
async function refreshQueue() {
  const res = await send({ type: 'GET_JOBS' });
  if (res && res.ok && Array.isArray(res.jobs)) {
    state.queue = res.jobs;
    renderQueue();
    // Completed jobs should now appear in Recent downloads.
    const hadTerminal = res.jobs.some(
      (j) => j.state === 'finished' || j.state === 'error' || j.state === 'cancelled'
    );
    if (hadTerminal) loadHistory();
  } else if (res && res.ok === false && res.running === false) {
    // v2.4: offline discovered by the queue poll - make sure the setup
    // card is up and the recovery watch is running (both idempotent).
    setOfflineVisible(true);
  }
}

/** Render the queue: live rows with progress + cancel, failed with retry. */
function renderQueue() {
  const list = $('jobsList');
  list.textContent = '';
  // v2.5: render EVERY job - the .jobs-list scrollbar handles long queues
  // (the old 12-row slice cap is gone).
  const jobs = state.queue;
  $('jobsEmpty').classList.toggle('hidden', jobs.length > 0);

  // v2.3: the Clear button only matters while at least one row is
  // finished / failed / cancelled (checked against the full queue).
  const hasClearable = state.queue.some(
    (j) => j.state === 'finished' || j.state === 'error' || j.state === 'cancelled'
  );
  $('clearJobsBtn').classList.toggle('hidden', !hasClearable);

  jobs.forEach((job) => {
    const st = String(job.state || 'queued');
    const li = document.createElement('li');
    li.className =
      'job-row' +
      (st === 'finished' ? ' finished' : '') +
      (st === 'error' ? ' failed' : '') +
      (st === 'cancelled' ? ' cancelled' : '');

    const top = document.createElement('div');
    top.className = 'job-name';
    const display =
      job.filename || job.title || job.quality || 'Download';
    top.textContent = display;
    top.title = display;
    li.appendChild(top);

    const active = st === 'queued' || st === 'downloading' || st === 'processing';
    if (active) {
      const raw = Number(job.progress);
      const pct = Number.isFinite(raw) ? Math.min(100, Math.max(0, raw)) : 0;
      const track = document.createElement('div');
      track.className = 'progress-track';
      const fill = document.createElement('div');
      fill.className = 'progress-fill';
      fill.style.width = pct + '%';
      track.appendChild(fill);
      li.appendChild(track);

      const meta = document.createElement('div');
      meta.className = 'job-meta';
      const parts = [st === 'queued' && job.queue_position
        ? 'Queued #' + job.queue_position
        : st.charAt(0).toUpperCase() + st.slice(1)];
      if (st !== 'queued') parts.push(Math.round(pct) + '%');
      if (st === 'downloading' && job.speed) parts.push(job.speed);
      if (st === 'downloading' && job.eta) parts.push('ETA ' + job.eta);
      meta.textContent = parts.join(' - ');
      li.appendChild(meta);
    } else {
      const stateLine = document.createElement('div');
      stateLine.className = 'job-state ' + (st === 'finished' ? 'ok' : 'err');
      stateLine.textContent =
        st === 'finished' ? 'Completed'
        : st === 'cancelled' ? 'Cancelled'
        : 'Failed';
      li.appendChild(stateLine);
      if (st !== 'finished' && job.error) {
        const errLine = document.createElement('div');
        errLine.className = 'job-error-text';
        errLine.textContent = job.error;
        li.appendChild(errLine);
      }
    }

    // v2 actions: cancel while active, retry after an error.
    if (active) {
      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'job-cancel';
      cancelBtn.textContent = 'Cancel';
      cancelBtn.title = 'Cancel this download';
      cancelBtn.addEventListener('click', () => cancelQueueJob(job.job_id));
      li.appendChild(cancelBtn);
    } else if (
      (st === 'error' || st === 'cancelled') && job.url && job.selector
    ) {
      // v2.3: cancelled rows may be retried too (not only failed ones).
      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'job-retry';
      retryBtn.textContent = 'Retry';
      retryBtn.title = 'Retry this download';
      retryBtn.addEventListener('click', () => retryQueueJob(job));
      li.appendChild(retryBtn);
    }

    list.appendChild(li);
  });
}

/** Cancel a queued/running job (POST /cancel via the background). */
async function cancelQueueJob(jobId) {
  const res = await send({ type: 'CANCEL_JOB', jobId: jobId });
  if (!res || !res.ok) {
    showErrorBanner((res && res.error) || 'Could not cancel the download.');
  }
  refreshQueue();
}

/** Retry a failed job with its original request parameters. */
async function retryQueueJob(job) {
  const res = await sendWithTimeout({
    type: 'START_DOWNLOAD',
    url: job.url,
    selector: job.selector,
    mode: job.mode || 'video',
    quality: job.quality || null,
    title: job.title || null,
    subtitle: job.subtitle || null,
  });
  if (res && res.ok) {
    showToast('Retry started');
    refreshQueue();
  } else {
    showErrorBanner((res && res.error) || 'Retry failed.');
  }
}

/* ------------------------------------------------------------------ */
/* Recent downloads (server history)                                   */
/* ------------------------------------------------------------------ */

/** Fetch GET_HISTORY and render the last 20 items (scrollable list). */
async function loadHistory() {
  const res = await sendWithTimeout({ type: 'GET_HISTORY' }, DEFAULT_TIMEOUT_MS);
  if (res && res.ok === false && res.running === false) {
    // v2.4: offline discovered here too - surface the setup card + watch
    // (idempotent; no-op when the card is already shown).
    setOfflineVisible(true);
  }
  const items = res && res.ok && Array.isArray(res.items) ? res.items.slice(0, 20) : [];
  renderHistory(items);
}

/** Render one row per history item: icon, title, badge, size, age. */
function renderHistory(items) {
  const list = $('recentList');
  list.textContent = '';
  $('recentEmpty').classList.toggle('hidden', items.length > 0);

  items.forEach((item) => {
    const li = document.createElement('li');
    li.className = 'recent-row';

    // State icon: green check for finished, red cross otherwise.
    const icon = document.createElement('span');
    icon.className = 'recent-icon ' + (item.state === 'finished' ? 'ok' : 'err');
    icon.innerHTML = item.state === 'finished' ? CHECK_SVG : CROSS_SVG; // static SVG only
    li.appendChild(icon);

    const title = document.createElement('span');
    title.className = 'recent-title';
    title.textContent = item.title || item.filename || 'Download';
    title.title = title.textContent;
    li.appendChild(title);

    if (item.quality) {
      const badge = document.createElement('span');
      badge.className = 'badge';
      badge.textContent = item.quality;
      li.appendChild(badge);
    }

    if (item.size_mb != null) {
      const size = document.createElement('span');
      size.className = 'recent-size';
      size.textContent = item.size_mb + ' MB';
      li.appendChild(size);
    }

    const when = document.createElement('span');
    when.className = 'recent-time';
    when.textContent = formatRelativeTime(item.finished_at);
    when.title = item.finished_at
      ? new Date(item.finished_at * 1000).toLocaleString()
      : '';
    li.appendChild(when);

    list.appendChild(li);
  });
}

/* ------------------------------------------------------------------ */
/* Boot (script is loaded at the end of <body>, DOM is ready)          */
/* ------------------------------------------------------------------ */

init();
