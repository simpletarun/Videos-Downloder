/**
 * YouTube Quality Downloader — background service worker (Chrome MV3).
 *
 * This worker is the single message hub between every UI surface (content
 * script on www.youtube.com, popup, options page) and the local companion
 * server (Python + yt-dlp) that performs the actual downloads.
 *
 * Responsibilities
 *   - Translate chrome.runtime message requests (shapes defined in
 *     CONTRACT.md) into REST calls against SERVER_BASE, with timeouts and
 *     offline detection (OfflineError).
 *   - Keep an in-memory registry of download jobs; poll the server once per
 *     second while at least one job is queued/downloading/processing.
 *   - Broadcast JOB_UPDATE messages to every YouTube tab, update the toolbar
 *     badge (percentage / OK / ERR) and raise desktop notifications when a
 *     job reaches a terminal state.
 *   - Persist user settings in chrome.storage.sync under 'yqd_settings',
 *     shallow-merged with DEFAULT_SETTINGS on every read.
 *   - Mirror the info cache and the in-flight job registry into
 *     chrome.storage.session (SECTION 12b) so both survive worker restarts.
 *   - Reload open YouTube tabs on install/update (SECTION 12c) so orphaned
 *     content scripts reconnect automatically.
 *
 * NOTE on MV3 lifecycle: Chrome may suspend this service worker at any time.
 * The info cache and the job registry are mirrored into chrome.storage.session
 * (SECTION 12b) and re-hydrated on startup, so they survive worker restarts;
 * GET_STATUS additionally falls back to asking the server directly, and
 * content scripts retry messages once. On install/update, every open YouTube
 * tab is reloaded (SECTION 12c) so orphaned content scripts reconnect.
 *
 * v2.3 hardening: every dispatch case runs inside its own per-handler
 * try/catch (guardedHandler), CLEAR_JOBS relays POST /jobs/clear, and
 * GET_VIDEO_INFO / GET_JOBS serve their chrome.storage.session caches when
 * the companion server cannot be reached, so a tab-switch restore or a popup
 * open right after a worker restart renders stale-but-real data instead of
 * leaving the UI hanging on an unanswered sendResponse.
 */

'use strict';

/* ==========================================================================
 * SECTION 1 — Constants
 * ========================================================================== */

/** Root URL of the local companion server (see server/server.py). */
const SERVER_BASE = 'http://127.0.0.1:8765';

/** chrome.storage.sync key under which the settings object is persisted. */
const SETTINGS_KEY = 'yqd_settings';

/**
 * chrome.storage.session keys (written by the SECTION 12b savers, read by
 * the SECTION 3 hydration IIFEs). session storage survives service-worker
 * restarts but is cleared when the browser exits. Declared here — ahead of
 * the SECTION 3 hydration IIFEs — so those never reference a const that is
 * still in its Temporal Dead Zone.
 */
const SESSION_INFO_KEY = 'yqd_info_cache';
const SESSION_JOBS_KEY = 'yqd_jobs';

/**
 * Defaults merged (shallow) into every settings read so consumers never see
 * missing keys. SAVE_SETTINGS also starts from these when nothing is stored.
 */
const DEFAULT_SETTINGS = {
  defaultQuality: '720p',
  defaultMode: 'video',
  showPageButton: true,
  notify: true,
};

/**
 * Exact contract wording used whenever the companion server cannot be
 * reached (connection refused, timeout, DNS failure, ...).
 */
const OFFLINE_MESSAGE =
  'Companion app not running - start it with start_server.sh / start_server.bat';

/** Video-info cache TTL — 10 minutes, per spec. */
const INFO_TTL_MS = 10 * 60 * 1000;

/** Finished/errored jobs stay in memory this long for late GET_STATUS calls. */
const FINISHED_JOB_TTL_MS = 5 * 60 * 1000;

/** Job polling cadence — a single 1 s interval drives all active jobs. */
const POLL_INTERVAL_MS = 1000;

/** Timeout for individual /status/<jobId> requests (shorter than default). */
const STATUS_TIMEOUT_MS = 8000;

/** Extra-short timeout for the PING_SERVER health probe (spec: 1500 ms). */
const PING_TIMEOUT_MS = 1500;

/** Timeout of the quiet startup health probe. */
const STARTUP_PROBE_TIMEOUT_MS = 3000;

/** How long the OK / ERR badge stays on the toolbar before being cleared. */
const BADGE_RESET_MS = 3000;

/**
 * If the server stays unreachable for this many consecutive polls while a
 * job is supposedly still active, the job is marked as errored so that the
 * poll loop (and any spinner in the UI) eventually stops instead of spinning
 * forever against a dead server.
 */
const MAX_POLL_FAILURES = 60;

/** Badge colors: red while downloading, green/red on success/failure. */
const BADGE_COLOR_PROGRESS = '#ff0000';
const BADGE_COLOR_OK = '#2e7d32';
const BADGE_COLOR_ERR = '#c62828';

/** Job states that still need polling. */
const ACTIVE_STATES = ['queued', 'downloading', 'processing'];

/**
 * v2.5: maximum number of URLs per batch the companion server accepts
 * (the server's own MAX_BATCH_URLS). normalizeBatchUrls caps the normalized
 * list here so an oversized batch is trimmed in the extension instead of
 * being rejected by the server after a pointless round-trip.
 */
const MAX_BATCH_URLS = 50;

/* ==========================================================================
 * SECTION 2 — OfflineError + serverFetch helper
 * ========================================================================== */

/**
 * Thrown by serverFetch() when the companion server cannot be reached at
 * all. Callers map this to {ok:false, running:false, error: OFFLINE_MESSAGE}
 * via errorResponse() so the UI can show the "start the companion app"
 * guidance instead of a generic error.
 */
class OfflineError extends Error {
  constructor() {
    super(OFFLINE_MESSAGE);
    this.name = 'OfflineError';
    this.offline = true;
  }
}

/**
 * Perform a fetch against SERVER_BASE with an AbortController timeout.
 *
 * - Returns the parsed JSON body on ANY HTTP status (the server answers
 *   business errors with HTTP 200 {"ok":false,...} and unknown jobs with
 *   HTTP 404 carrying the same shape) — callers inspect `data.ok`.
 * - Throws OfflineError on network failure (fetch rejects with TypeError)
 *   and on our own timeout (AbortError) — both mean "cannot talk to the
 *   companion app right now".
 * - Returns null if the body could not be parsed as JSON (e.g. some other
 *   process grabbed the port and answered HTML) so callers can react.
 *
 * @param {string} path      Path starting with "/", e.g. "/health".
 * @param {object} [options] {method?: string, body?: any}
 * @param {number} [timeoutMs=15000]
 * @returns {Promise<object|null>} parsed JSON, or null when unreadable.
 */
async function serverFetch(path, options = {}, timeoutMs = 15000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let response;
  try {
    const fetchOptions = {
      method: options.method || 'GET',
      signal: controller.signal,
    };
    // Only attach a JSON content-type when there is a body to send.
    if (options.body !== undefined && options.body !== null) {
      fetchOptions.headers = { 'Content-Type': 'application/json' };
      fetchOptions.body = JSON.stringify(options.body);
    }
    response = await fetch(SERVER_BASE + path, fetchOptions);
  } catch (err) {
    // Network failure => TypeError; our timeout => AbortError. Both are
    // mapped to the special OfflineError per the spec.
    throw new OfflineError();
  } finally {
    clearTimeout(timer); // never leak the timeout handle
  }
  // The server always speaks JSON; parse defensively so a non-JSON answer
  // (wrong process on the port, proxy, ...) becomes null instead of a throw.
  try {
    return await response.json();
  } catch (err) {
    return null;
  }
}

/**
 * Map a thrown error to the response shape the contract requires.
 * OfflineError => {ok:false, running:false, error: OFFLINE_MESSAGE};
 * anything else => {ok:false, error:<message>}.
 */
function errorResponse(err) {
  if (err instanceof OfflineError) {
    return { ok: false, running: false, error: OFFLINE_MESSAGE };
  }
  return { ok: false, error: (err && err.message) || 'Unexpected error' };
}

/* ==========================================================================
 * SECTION 3 — In-memory state
 * ========================================================================== */

/**
 * Video-info cache: Map<videoId, {info: object, fetchedAt: number}>.
 * Mirrored into chrome.storage.session (SECTION 12b) and re-hydrated below,
 * so it survives service-worker suspensions.
 */
const infoCache = new Map();

/**
 * Job registry: Map<jobId, jobRecord> where jobRecord mirrors the server's
 * /status payload plus bookkeeping fields (url, selector, failures).
 * Seeded immediately by START_DOWNLOAD so GET_STATUS answers instantly.
 * Mirrored into chrome.storage.session (SECTION 12b) so in-flight jobs
 * survive a service-worker restart.
 */
const jobs = new Map();

/** Handle of the single 1 s polling interval, or null when not polling. */
let pollTimer = null;

/** Re-entrancy guard so a slow tick never overlaps the next one. */
let pollInFlight = false;

/* --------------------------------------------------------------------------
 * Hydration from chrome.storage.session (storage keys: SECTION 1; throttled
 * savers: SECTION 12b).
 *
 * MV3 suspends this worker after ~30 s idle and both Maps above die with it.
 * The two async IIFEs below re-fill them from session storage at startup.
 * They are deliberately module-top-level (hydration must begin before the
 * first message arrives) and can never throw — every failure degrades to the
 * previous memory-only behaviour.
 */

/**
 * Resolves once the video-info cache has been hydrated from
 * chrome.storage.session. Awaited by handleGetVideoInfo before its cache
 * lookup; best-effort, and the await is a single chrome.storage.session.get,
 * so it cannot block message handling unboundedly.
 */
const infoCacheHydrated = (async () => {
  try {
    if (!chrome.storage || !chrome.storage.session) return;
    const got = await chrome.storage.session.get(SESSION_INFO_KEY);
    const stored = got && got[SESSION_INFO_KEY];
    if (stored && typeof stored === 'object') {
      for (const [videoId, entry] of Object.entries(stored)) {
        if (
          entry && entry.info &&
          typeof entry.fetchedAt === 'number' &&
          !infoCache.has(videoId)
        ) {
          infoCache.set(videoId, entry);
        }
      }
    }
  } catch (err) {
    /* session storage unavailable — memory-only cache */
  }
})();

/**
 * Resolves once the job registry has been hydrated from
 * chrome.storage.session. Active jobs (queued/downloading/processing) are
 * always resumed — the companion server may still be running them and the
 * poller reconciles on the next /status answer. Terminal jobs are only
 * resumed inside their FINISHED_JOB_TTL_MS retention window so late
 * GET_STATUS calls keep working after a worker restart. Once hydration is
 * done, ensurePolling() is called so resumed jobs keep polling even if no
 * message ever arrives.
 */
const jobsHydrated = (async () => {
  try {
    if (chrome.storage && chrome.storage.session) {
      const got = await chrome.storage.session.get(SESSION_JOBS_KEY);
      const stored = got && got[SESSION_JOBS_KEY];
      if (stored && typeof stored === 'object') {
        const now = Date.now();
        for (const [jobId, record] of Object.entries(stored)) {
          if (!jobId) continue; // entry missing its jobId — skip
          if (
            !record || typeof record !== 'object' ||
            typeof record.state !== 'string'
          ) {
            continue;
          }
          const isTerminal =
            record.state === 'finished' ||
            record.state === 'error' ||
            record.state === 'cancelled';
          let finishedAt = 0;
          if (typeof record.finishedAt === 'number') {
            finishedAt = record.finishedAt;
          } else if (typeof record.savedAt === 'number') {
            finishedAt = record.savedAt;
          }
          if (isTerminal && (!finishedAt || now - finishedAt >= FINISHED_JOB_TTL_MS)) {
            continue; // retention window already passed — drop
          }
          if (jobs.has(jobId)) continue;
          try {
            delete record.savedAt; // persistence bookkeeping, not contract data
          } catch (err) {
            /* ignore */
          }
          jobs.set(jobId, record);
          if (isTerminal) {
            // Mirror onJobTerminal's retention: no terminal transition ran in
            // this worker instance, so schedule the forget here.
            const remaining = Math.max(0, FINISHED_JOB_TTL_MS - (now - finishedAt));
            setTimeout(() => {
              try {
                if (jobs.get(jobId) === record) jobs.delete(jobId);
              } catch (err) {
                /* ignore */
              }
            }, remaining);
          }
        }
      }
    }
  } catch (err) {
    /* session storage unavailable — memory-only registry */
  }
  // Resumed active jobs must keep polling even if no message ever arrives.
  try {
    ensurePolling();
  } catch (err) {
    /* ignore — polling restarts on the next message anyway */
  }
})();

/* ==========================================================================
 * SECTION 4 — Settings helpers
 * ========================================================================== */

/**
 * Read settings from chrome.storage.sync and shallow-merge them over
 * DEFAULT_SETTINGS so every returned object has all four keys.
 * Never throws — storage failures degrade to the defaults.
 */
async function readSettings() {
  try {
    const stored = await chrome.storage.sync.get(SETTINGS_KEY);
    const raw = stored ? stored[SETTINGS_KEY] : null;
    return Object.assign(
      {},
      DEFAULT_SETTINGS,
      raw && typeof raw === 'object' ? raw : {}
    );
  } catch (err) {
    // Storage unavailable (e.g. transient SW shutdown) — fall back to defaults.
    return Object.assign({}, DEFAULT_SETTINGS);
  }
}

/* ==========================================================================
 * SECTION 5 — Badge helpers
 * ========================================================================== */

/** Show the rounded download percentage on the toolbar badge (max '99'). */
function showProgressBadge(job) {
  try {
    const pct = Math.max(
      0,
      Math.min(99, Math.round(typeof job.progress === 'number' ? job.progress : 0))
    );
    chrome.action.setBadgeText({ text: String(pct) });
    chrome.action.setBadgeBackgroundColor({ color: BADGE_COLOR_PROGRESS });
  } catch (err) {
    // chrome.action unavailable or SW shutting down — badge is cosmetic.
  }
}

/**
 * Show 'OK' (green) or 'ERR' (red) for BADGE_RESET_MS, then clear it.
 * If another job became active during those 3 seconds, its percentage is
 * shown instead of an empty badge.
 */
function showTerminalBadge(job) {
  try {
    const ok = job.state === 'finished';
    chrome.action.setBadgeText({ text: ok ? 'OK' : 'ERR' });
    chrome.action.setBadgeBackgroundColor({ color: ok ? BADGE_COLOR_OK : BADGE_COLOR_ERR });
    setTimeout(() => {
      try {
        const active = firstActiveJob();
        if (active) {
          showProgressBadge(active);
        } else {
          chrome.action.setBadgeText({ text: '' });
        }
      } catch (err) {
        /* ignore — cosmetic only */
      }
    }, BADGE_RESET_MS);
  } catch (err) {
    /* ignore — cosmetic only */
  }
}

/** Return the first job that is still actively downloading, if any. */
function firstActiveJob() {
  for (const job of jobs.values()) {
    if (job.state === 'downloading' || job.state === 'processing') return job;
  }
  return null;
}

/* ==========================================================================
 * SECTION 6 — Notifications (best-effort, never break the job flow)
 * ========================================================================== */

/**
 * Fire a desktop notification for a finished/failed job, but only when the
 * user has notifications enabled (settings.notify === true).
 */
async function maybeNotify(job) {
  try {
    const settings = await readSettings();
    if (!settings.notify) return;
    const finished = job.state === 'finished';
    const options = {
      type: 'basic',
      iconUrl: chrome.runtime.getURL('icons/icon128.png'),
      title: finished ? 'Download complete' : 'Download failed',
      message: finished
        ? (job.filename || job.title || 'Your download is ready.')
        : (job.error || 'Unknown error'),
    };
    // notifications.create returns a promise in MV3 when no callback is given.
    const result = chrome.notifications.create(options);
    if (result && typeof result.catch === 'function') result.catch(() => {});
  } catch (err) {
    // Notifications are strictly optional — swallow any failure.
  }
}

/* ==========================================================================
 * SECTION 7 — Broadcasting progress to YouTube tabs
 * ========================================================================== */

/**
 * Send a one-way {type:'JOB_UPDATE', ...} broadcast to every tab whose URL
 * matches '*://www.youtube.com/*'. Tabs without the content script (or ones
 * that were closed mid-flight) reject the send — those failures are ignored
 * on purpose.
 *
 * v2.5: the payload also carries the saved caption sidecar path as
 * subtitleFile (plus its snake_case twin subtitle_file, mirroring the dual
 * queuePosition/queue_position pattern) so the on-page panel learns the
 * subtitle file immediately instead of waiting for a GET_JOBS snapshot.
 */
async function broadcastJobUpdate(jobId, job) {
  try {
    if (!chrome.tabs || typeof chrome.tabs.query !== 'function') return;
    const tabs = await chrome.tabs.query({ url: '*://www.youtube.com/*' });
    if (!Array.isArray(tabs)) return;
    const message = {
      type: 'JOB_UPDATE',
      jobId: jobId,
      state: job.state,
      progress: typeof job.progress === 'number' ? job.progress : 0,
      filename: job.filename || null,
      filepath: job.filepath || null,
      title: job.title || null,
      error: job.error || null,
      queuePosition: job.queue_position || null, // v2: queue view
      // v2.5: saved caption sidecar path (null when the job has none).
      subtitleFile: job.subtitle_file || null,
      subtitle_file: job.subtitle_file || null,
    };
    for (const tab of tabs) {
      try {
        const result = chrome.tabs.sendMessage(tab.id, message);
        // Promise-style rejection (no content script / closed port) — ignore.
        if (result && typeof result.catch === 'function') result.catch(() => {});
      } catch (err) {
        // Synchronous throw (tab gone, context invalidated) — ignore.
      }
    }
  } catch (err) {
    // Broadcasting is best-effort; a failure must never break polling.
  }
}

/* ==========================================================================
 * SECTION 8 — Job polling loop (single setInterval, runs only when needed)
 * ========================================================================== */

/** True while at least one tracked job is queued/downloading/processing. */
function hasActiveJobs() {
  for (const job of jobs.values()) {
    if (ACTIVE_STATES.indexOf(job.state) !== -1) return true;
  }
  return false;
}

function startPolling() {
  if (pollTimer !== null) return; // exactly one interval, ever
  pollTimer = setInterval(pollTick, POLL_INTERVAL_MS);
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

/** Start or stop the shared interval so it runs ONLY while jobs are active. */
function ensurePolling() {
  if (hasActiveJobs()) {
    startPolling();
  } else {
    stopPolling();
  }
}

/**
 * One housekeeping step for a job that reached finished/error:
 * badge, notification, 5-minute retention, and polling re-evaluation.
 */
function onJobTerminal(jobId, job) {
  // Stamp the terminal timestamp once (idempotent) so the session-persisted
  // record (SECTION 12b) can be age-limited across service-worker restarts.
  // pollTick and handleCancelJob both route every terminal transition through
  // here, so this covers all paths that set a terminal state directly.
  try {
    if (job && !job.finishedAt) job.finishedAt = Date.now();
  } catch (err) {
    /* ignore */
  }
  try {
    showTerminalBadge(job);
  } catch (err) {
    /* ignore */
  }
  try {
    const p = maybeNotify(job);
    if (p && typeof p.catch === 'function') p.catch(() => {});
  } catch (err) {
    /* ignore */
  }
  // Keep the terminal record around for 5 minutes so a late GET_STATUS
  // (e.g. from a background tab) still resolves, then forget it.
  setTimeout(() => {
    try {
      jobs.delete(jobId);
    } catch (err) {
      /* ignore */
    }
  }, FINISHED_JOB_TTL_MS);
  ensurePolling(); // stops the interval when nothing is active anymore
}

/**
 * The single poll tick: asks the server for the status of every active job,
 * merges the answer into the in-memory record and broadcasts it to tabs.
 */
async function pollTick() {
  if (pollInFlight) return; // previous tick still in flight
  pollInFlight = true;
  try {
    if (!hasActiveJobs()) {
      stopPolling();
      return;
    }
    // Snapshot the active job ids at tick start.
    const activeIds = [];
    jobs.forEach((job, jobId) => {
      if (ACTIVE_STATES.indexOf(job.state) !== -1) activeIds.push(jobId);
    });

    for (const jobId of activeIds) {
      const job = jobs.get(jobId);
      if (!job) continue; // pruned in the meantime

      let data = null;
      try {
        data = await serverFetch(
          '/status/' + encodeURIComponent(jobId),
          {},
          STATUS_TIMEOUT_MS
        );
      } catch (err) {
        // Server unreachable mid-download: keep the job as-is and retry on
        // the next tick, but give up after a generous number of failures so
        // the loop cannot spin forever against a dead server.
        job.failures = (job.failures || 0) + 1;
        if (job.failures >= MAX_POLL_FAILURES) {
          job.state = 'error';
          job.error = 'Lost contact with the companion app while downloading.';
          onJobTerminal(jobId, job);
          await broadcastJobUpdate(jobId, job);
        }
        continue;
      }

      if (!data || typeof data !== 'object') {
        continue; // unreadable body — try again next tick
      }

      if (data.ok === false) {
        // The server explicitly rejected the job (e.g. HTTP 404 after the
        // companion app restarted and lost its job list). Surface that as a
        // job error instead of polling forever.
        job.state = 'error';
        job.error = data.error || 'Job not found on the companion server.';
        onJobTerminal(jobId, job);
        await broadcastJobUpdate(jobId, job);
        continue;
      }

      // Merge the server status into the local record (defensively, field
      // by field, so a partially-shaped answer cannot wipe our state).
      job.failures = 0;
      if (typeof data.state === 'string' && data.state) job.state = data.state;
      if (typeof data.progress === 'number' && isFinite(data.progress)) {
        job.progress = data.progress;
      }
      if (typeof data.speed === 'string' && data.speed) job.speed = data.speed;
      if (typeof data.eta === 'string' && data.eta) job.eta = data.eta;
      if (typeof data.filename === 'string' && data.filename) job.filename = data.filename;
      if (typeof data.title === 'string' && data.title) job.title = data.title;
      if (typeof data.mode === 'string' && data.mode) job.mode = data.mode;
      if (typeof data.quality === 'string' && data.quality) job.quality = data.quality;
      // v2: the server reports the finished file's on-disk path once known.
      if (typeof data.filepath === 'string' && data.filepath) job.filepath = data.filepath;
      // v2.5: the saved caption sidecar path, once the server reports it —
      // broadcastJobUpdate relays it to the on-page panel.
      if (typeof data.subtitle_file === 'string' && data.subtitle_file) {
        job.subtitle_file = data.subtitle_file;
      }
      job.error = data.error || null;
      if (typeof data.queue_position === 'number' && data.queue_position > 0) {
        job.queue_position = data.queue_position;
      } else {
        job.queue_position = null;
      }

      await broadcastJobUpdate(jobId, job);

      if (
        job.state === 'finished' ||
        job.state === 'error' ||
        job.state === 'cancelled' // v2: user-initiated cancellation
      ) {
        onJobTerminal(jobId, job);
      }
    }

    // Persist the job registry once per tick (NOT per merged field — the
    // saver throttles to a single chrome.storage.session write) so active
    // downloads survive a service-worker suspension.
    scheduleJobsSessionSave();

    // Stop the interval if every job reached a terminal state this tick.
    ensurePolling();
  } catch (err) {
    // The poll loop must never die: log quietly and keep going.
    try {
      console.warn('[YQD] poll tick failed:', err);
    } catch (e) {
      /* ignore */
    }
  } finally {
    pollInFlight = false;
  }
}

/* ==========================================================================
 * SECTION 9 — URL helper
 * ========================================================================== */

/** Best-effort extraction of a YouTube video id from an arbitrary URL. */
function extractVideoId(url) {
  try {
    const parsed = new URL(url);
    const v = parsed.searchParams.get('v');
    if (v && v.trim()) return v.trim();
    // /shorts/<id>, /embed/<id>, /live/<id>, /v/<id> path forms
    const m = parsed.pathname.match(/^\/(?:shorts|embed|live|v)\/([A-Za-z0-9_-]{11})/);
    if (m) return m[1];
    // youtu.be/<id> short links
    if (parsed.hostname === 'youtu.be') {
      const tail = parsed.pathname.replace(/^\/+/, '');
      return tail || null;
    }
    return null;
  } catch (err) {
    return null;
  }
}

/* --------------------------------------------------------------------------
 * v2.5 batch normalization (defense-in-depth): the popup already extracts
 * URLs, but older versions (and hand-pasted text) sent glued/broken entries
 * such as "https://youtu.be/ABChttps://youtu.be/XYZ". The helpers below
 * re-extract EVERY YouTube link inside each entry, canonicalize it, strip
 * junk params, dedupe and cap the list BEFORE handleStartBatch builds its
 * request body.
 * ------------------------------------------------------------------------ */

/**
 * Matches YouTube URL-ish runs anywhere inside an arbitrary text entry.
 * The protocol/www prefix is optional so both pasted "https://youtu.be/..."
 * links and bare "youtube.com/..." forms are found; whitespace, quotes and
 * angle brackets terminate a match.
 */
const YT_URL_SCAN_RE =
  /(?:https?:\/\/)?(?:www\.)?(?:youtube\.com\/[^\s"'<>]+|youtu\.be\/[^\s"'<>]+)/gi;

/**
 * Real YouTube video ids are exactly 11 characters of [A-Za-z0-9_-] (the
 * companion server relies on the same invariant). Anything longer means
 * glued junk (e.g. "...v=ABCDEF12345https://..." where the URL scan could
 * not split) — keep the first 11 characters when they form a clean id run,
 * otherwise reject.
 *
 * @param {any} rawId Raw id (a v= param value or a youtu.be path tail).
 * @returns {string|null} A clean 11-char video id, or null.
 */
function canonicalBatchVideoId(rawId) {
  if (typeof rawId !== 'string') return null;
  const id = rawId.trim();
  if (/^[A-Za-z0-9_-]{11}$/.test(id)) return id;
  if (id.length > 11 && /^[A-Za-z0-9_-]{11}$/.test(id.slice(0, 11))) {
    return id.slice(0, 11);
  }
  return null;
}

/**
 * Canonicalize ONE YouTube URL candidate into
 * {kind:'video'|'playlist', id, url}, or null when it is not a usable
 * YouTube link. The canonical URL is rebuilt from the id alone, which
 * strips junk params (si, t, start, index, pp, feature, ...) in one go.
 * A URL carrying BOTH a video id and list= keeps only the video form;
 * a playlist?list=... link or any list= param without a video id becomes
 * the canonical playlist URL.
 *
 * @param {string} candidate One trimmed URL-ish candidate.
 * @returns {{kind: string, id: string, url: string}|null}
 */
function canonicalBatchUrl(candidate) {
  if (typeof candidate !== 'string') return null;
  let withProto = candidate.trim().replace(/[),.;:!?"']+$/, '');
  if (!withProto) return null;
  if (!/^https?:\/\//i.test(withProto)) withProto = 'https://' + withProto;
  let parsed = null;
  try {
    parsed = new URL(withProto);
  } catch (err) {
    return null; // not parseable as a URL at all
  }
  const host = (parsed.hostname || '').replace(/^www\./i, '').toLowerCase();
  const okHost =
    host === 'youtube.com' ||
    host === 'm.youtube.com' ||
    host === 'music.youtube.com' ||
    host === 'youtube-nocookie.com' ||
    host === 'youtu.be';
  if (!okHost) return null;

  // Reuse extractVideoId: watch?v=, /shorts/, /embed/, /live/, /v/ and
  // youtu.be/<id> are all covered there.
  const videoId = canonicalBatchVideoId(extractVideoId(withProto));
  if (videoId) {
    return {
      kind: 'video',
      id: videoId,
      url: 'https://www.youtube.com/watch?v=' + videoId,
    };
  }
  let listId = '';
  try {
    listId = (parsed.searchParams.get('list') || '').trim();
  } catch (err) {
    listId = '';
  }
  if (listId && /^[A-Za-z0-9_-]+$/.test(listId)) {
    return {
      kind: 'playlist',
      id: listId,
      url: 'https://www.youtube.com/playlist?list=' + listId,
    };
  }
  return null;
}

/**
 * Split ONE raw batch entry into individual YouTube URL candidates. An
 * entry may hold several glued links ("...be/ABChttps://...be/XYZ"): the
 * scan matches the whole run, so each match is re-split before every
 * embedded protocol prefix (zero-width lookahead). Returns [] when nothing
 * YouTube-like is found — the caller drops such entries silently.
 *
 * @param {any} entry One raw batch entry (must be a string to yield anything).
 * @returns {string[]} URL candidates (possibly empty).
 */
function splitGluedBatchEntry(entry) {
  if (typeof entry !== 'string') return [];
  const candidates = [];
  try {
    const matches = entry.match(YT_URL_SCAN_RE) || [];
    for (const match of matches) {
      const pieces = match.split(/(?=https?:\/\/)/i);
      for (const piece of pieces) {
        const trimmed = piece.trim();
        if (trimmed) candidates.push(trimmed);
      }
    }
  } catch (err) {
    return []; // exotic input — drop the entry rather than throw
  }
  return candidates;
}

/**
 * normalizeBatchUrls(urls) — pure helper behind START_BATCH (v2.5).
 *
 * Extracts every YouTube link from each string entry, canonicalizes it to
 * 'https://www.youtube.com/watch?v=<id>' or
 * 'https://www.youtube.com/playlist?list=<listId>', dedupes by video /
 * playlist id (first occurrence wins, order preserved) and caps the result
 * at MAX_BATCH_URLS. Entries that yield nothing (non-YouTube garbage) are
 * dropped silently. Never throws — returns whatever was collected.
 *
 * @param {Array} urls Raw batch entries (anything non-array -> []).
 * @returns {string[]} Normalized, deduped, capped YouTube URLs.
 */
function normalizeBatchUrls(urls) {
  const out = [];
  try {
    const seen = new Set();
    const list = Array.isArray(urls) ? urls : [];
    for (const entry of list) {
      for (const candidate of splitGluedBatchEntry(entry)) {
        const canon = canonicalBatchUrl(candidate);
        if (!canon) continue; // non-YouTube garbage — dropped silently
        const key = (canon.kind === 'video' ? 'v:' : 'p:') + canon.id;
        if (seen.has(key)) continue;
        seen.add(key);
        out.push(canon.url);
        if (out.length >= MAX_BATCH_URLS) return out; // server cap reached
      }
    }
  } catch (err) {
    // Normalization is best-effort — keep whatever was collected so far.
  }
  return out;
}

/* ==========================================================================
 * SECTION 10 — Message handlers (one per request type in CONTRACT.md)
 * ========================================================================== */

/** PING_SERVER — short 1500 ms health probe used by the popup/UI. */
async function handlePingServer() {
  try {
    const health = await serverFetch('/health', {}, PING_TIMEOUT_MS);
    if (!health || typeof health !== 'object') {
      return {
        ok: false,
        running: false,
        error: 'Companion app returned an unreadable response.',
      };
    }
    return { ok: true, running: true, health: health };
  } catch (err) {
    if (err instanceof OfflineError) {
      return { ok: false, running: false, error: OFFLINE_MESSAGE };
    }
    return { ok: false, running: false, error: (err && err.message) || 'Unexpected error' };
  }
}

/**
 * Best-effort lookup of a cached video-info payload for one video id.
 *
 * Checks the in-memory cache first (hydrated from chrome.storage.session by
 * the SECTION 3 IIFE) and then session storage itself. Unlike the fresh
 * TTL-hit path in handleGetVideoInfo this deliberately IGNORES INFO_TTL_MS:
 * when the companion server is unreachable, a stale render beats an error
 * (content.js treats cached:true as "render instantly, refresh later").
 * Never throws — a cache-read failure must never become its own error path.
 *
 * @param {string|null} videoId Extracted YouTube video id, or null.
 * @returns {Promise<object|null>} The cached info object, or null.
 */
async function findCachedInfo(videoId) {
  try {
    if (!videoId) return null;
    try {
      await infoCacheHydrated; // memory cache now reflects session storage
    } catch (err) {
      /* hydration failure — continue with whatever memory holds */
    }
    const memHit = infoCache.get(videoId);
    if (memHit && memHit.info && typeof memHit.info === 'object') {
      return memHit.info;
    }
    if (!chrome.storage || !chrome.storage.session) return null;
    const got = await chrome.storage.session.get(SESSION_INFO_KEY);
    const stored = got && got[SESSION_INFO_KEY];
    const entry = stored && typeof stored === 'object' ? stored[videoId] : null;
    if (entry && entry.info && typeof entry.info === 'object') {
      try {
        infoCache.set(videoId, entry); // repopulate: next lookup is sync
      } catch (err) {
        /* ignore */
      }
      return entry.info;
    }
    return null;
  } catch (err) {
    return null;
  }
}

/**
 * GET_VIDEO_INFO — POST /formats with a 10-minute in-memory cache keyed by
 * video id. The response info always carries an `ffmpeg` boolean so the UI
 * knows whether MP3 extraction is available.
 */
async function handleGetVideoInfo(msg) {
  const url = msg && typeof msg.url === 'string' ? msg.url : null;
  if (!url) return { ok: false, error: 'Missing url' };

  // v2: playlist requests are never cached as video info - they return the
  // entry list the caller (panel/popup) turns into a batch download.
  if (msg.playlist === true) {
    let playlistData = null;
    try {
      playlistData = await serverFetch('/formats', {
        method: 'POST',
        body: { url: url, playlist: true },
      });
    } catch (err) {
      return errorResponse(err);
    }
    if (!playlistData || typeof playlistData !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    return playlistData; // {ok, playlist:true, entries,...} or {ok:false,...}
  }

  // 0) Hydrate the session-persisted part of the cache before the lookup
  // below (a single chrome.storage.session.get). A hydration failure must
  // never break the handler — fall back to the memory-only cache.
  try {
    await infoCacheHydrated;
  } catch (err) {
    /* hydration failure — continue memory-only */
  }

  // 1) Cache lookup (keyed by video id, TTL INFO_TTL_MS).
  const requestedId = extractVideoId(url);
  if (requestedId) {
    const hit = infoCache.get(requestedId);
    if (hit && Date.now() - hit.fetchedAt < INFO_TTL_MS) {
      return { ok: true, info: hit.info };
    }
  }

  // 2) Ask the server. When the live fetch fails (or the answer is
  // unreadable) but a cached payload for THIS video exists in
  // chrome.storage.session, serve it with cached:true instead of an error —
  // the tab-switch restore path: content.js renders instantly and refreshes
  // later instead of hanging on "Loading formats...".
  let data = null;
  try {
    data = await serverFetch('/formats', { method: 'POST', body: { url: url } });
  } catch (err) {
    const cachedHit = await findCachedInfo(requestedId);
    if (cachedHit) return { ok: true, info: cachedHit, cached: true };
    return errorResponse(err); // OfflineError => contract offline shape
  }
  if (!data || typeof data !== 'object') {
    const cachedHit = await findCachedInfo(requestedId);
    if (cachedHit) return { ok: true, info: cachedHit, cached: true };
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) {
    return data; // business error: {ok:false, error:"..."} passed through
  }

  // 3) Normalize the info object and guarantee the ffmpeg flag is boolean.
  const info = Object.assign({}, data);
  delete info.ok;
  info.ffmpeg = !!info.ffmpeg;

  // 4) Cache under the server-reported id (fallback: the extracted one).
  const cacheId =
    typeof info.video_id === 'string' && info.video_id ? info.video_id : requestedId;
  if (cacheId) {
    infoCache.set(cacheId, { info: info, fetchedAt: Date.now() });
    scheduleInfoSessionSave(); // throttled write-through (SECTION 12b)
  }

  return { ok: true, info: info };
}

/**
 * START_DOWNLOAD — POST /download, seed the in-memory job record so polling
 * (and GET_STATUS) work immediately, then answer {ok:true, jobId}.
 */
async function handleStartDownload(msg) {
  const url = msg && typeof msg.url === 'string' ? msg.url : null;
  const selector = msg && typeof msg.selector === 'string' ? msg.selector : null;
  if (!url || !selector) return { ok: false, error: 'Missing url or selector' };

  const body = {
    url: url,
    selector: selector,
    mode: (msg && msg.mode) || 'video',
    quality: (msg && msg.quality) || null,
    title: (msg && msg.title) || null,
    subtitle: (msg && typeof msg.subtitle === 'string' && msg.subtitle)
      ? msg.subtitle
      : null, // v2: optional subtitle language
  };

  let data = null;
  try {
    data = await serverFetch('/download', { method: 'POST', body: body });
  } catch (err) {
    return errorResponse(err);
  }
  if (!data || typeof data !== 'object') {
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) return data;

  const jobId =
    typeof data.job_id === 'string' && data.job_id ? data.job_id : null;
  if (!jobId) {
    return { ok: false, error: 'Companion app did not return a job id.' };
  }

  // Seed the in-memory record with the request fields so the poller picks
  // the job up on its next tick and GET_STATUS never misses.
  jobs.set(jobId, {
    state: 'queued',
    progress: 0,
    speed: null,
    eta: null,
    filename: null,
    filepath: null,
    title: body.title,
    mode: body.mode,
    quality: body.quality,
    url: body.url,
    selector: body.selector,
    subtitle: body.subtitle,
    error: null,
    failures: 0,
    queue_position: null, // same seed shape as the START_BATCH seeds
  });

  scheduleJobsSessionSave(); // persist the seed (SECTION 12b)
  ensurePolling();
  return { ok: true, jobId: jobId };
}

/**
 * GET_STATUS — fast path from the in-memory Map (also serves jobs kept for
 * 5 minutes after completion); slow path asks the server directly, which
 * covers the case where the service worker was restarted and lost its Map.
 */
async function handleGetStatus(msg) {
  const jobId = msg && typeof msg.jobId === 'string' ? msg.jobId : null;
  if (!jobId) return { ok: false, error: 'Missing jobId' };

  // Ensure the session-persisted registry is re-filled before the local
  // lookup, so a job started before a worker restart is still found in the
  // fast path (the SECTION 3 IIFE usually finished long before this runs).
  try {
    await jobsHydrated;
  } catch (err) {
    /* hydration failure — continue memory-only */
  }

  const local = jobs.get(jobId);
  if (local) return { ok: true, status: local };

  try {
    const data = await serverFetch('/status/' + encodeURIComponent(jobId));
    if (!data || typeof data !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    if (data.ok === false) {
      return { ok: false, error: data.error || 'Job not found.' };
    }
    return { ok: true, status: data };
  } catch (err) {
    return errorResponse(err);
  }
}

/** GET_HISTORY — straight passthrough of GET /history items. */
async function handleGetHistory() {
  try {
    const data = await serverFetch('/history');
    if (!data || typeof data !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    if (data.ok === false) {
      return { ok: false, error: data.error || 'History is unavailable.' };
    }
    return { ok: true, items: Array.isArray(data.items) ? data.items : [] };
  } catch (err) {
    return errorResponse(err);
  }
}

/**
 * START_BATCH (v2) — POST /download with "urls": [...] and shared
 * mode/quality/selector. Every returned job id is seeded into the in-memory
 * job map so polling picks them up immediately. Used by the playlist
 * downloader and the popup's multi-URL box.
 *
 * v2.5 defense-in-depth: the raw list first runs through normalizeBatchUrls
 * BEFORE validation and body building — every YouTube link inside each entry
 * is re-extracted (older popups sent glued URLs like
 * "https://youtu.be/ABChttps://youtu.be/XYZ"), canonicalized, deduped and
 * capped at MAX_BATCH_URLS. When nothing valid remains the handler answers
 * {ok:false, error:'No valid YouTube URLs were found in the batch.'} without
 * calling the server.
 */
async function handleStartBatch(msg) {
  const rawUrls = msg && Array.isArray(msg.urls) ? msg.urls : [];
  const hadEntries = rawUrls.some((u) => typeof u === 'string' && u.trim());
  const urls = normalizeBatchUrls(rawUrls); // v2.5: split/canonical/dedupe/cap
  if (!urls.length) {
    return {
      ok: false,
      error: hadEntries
        ? 'No valid YouTube URLs were found in the batch.'
        : 'Missing urls',
    };
  }
  const selector = msg && typeof msg.selector === 'string' ? msg.selector : null;
  if (!selector) return { ok: false, error: 'Missing selector' };

  const body = {
    urls: urls,
    selector: selector,
    mode: (msg && msg.mode) || 'video',
    quality: (msg && msg.quality) || null,
    title: (msg && msg.title) || null,
    subtitle: (msg && typeof msg.subtitle === 'string' && msg.subtitle)
      ? msg.subtitle
      : null,
  };

  let data = null;
  try {
    data = await serverFetch('/download', { method: 'POST', body: body });
  } catch (err) {
    return errorResponse(err);
  }
  if (!data || typeof data !== 'object') {
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) return data;

  const jobIds = Array.isArray(data.job_ids) ? data.job_ids : [];
  if (!jobIds.length) {
    return { ok: false, error: 'Companion app did not return any job ids.' };
  }

  // Seed one in-memory record per job (same shape as START_DOWNLOAD).
  jobIds.forEach((jobId) => {
    jobs.set(jobId, {
      state: 'queued',
      progress: 0,
      speed: null,
      eta: null,
      filename: null,
      filepath: null,
      title: body.title,
      mode: body.mode,
      quality: body.quality,
      url: null,
      selector: body.selector,
      subtitle: body.subtitle,
      error: null,
      failures: 0,
      queue_position: null,
    });
  });

  scheduleJobsSessionSave(); // persist the seeds (SECTION 12b)
  ensurePolling();
  // count = the normalized URL count actually sent to the server (v2.5).
  return { ok: true, jobIds: jobIds, count: urls.length };
}

/**
 * CANCEL_JOB (v2) — POST /cancel and reflect the state locally so UIs stop
 * showing progress right away. Cancelled jobs terminate asynchronously on
 * the server (the poller picks up the final 'cancelled' state).
 */
async function handleCancelJob(msg) {
  const jobId = msg && typeof msg.jobId === 'string' ? msg.jobId : null;
  if (!jobId) return { ok: false, error: 'Missing jobId' };

  let data = null;
  try {
    data = await serverFetch('/cancel', {
      method: 'POST',
      body: { job_id: jobId },
    });
  } catch (err) {
    return errorResponse(err);
  }
  if (!data || typeof data !== 'object') {
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) return data;

  const local = jobs.get(jobId);
  if (local && data.state === 'cancelled') {
    local.state = 'cancelled';
    local.error = local.error || 'Cancelled by user.';
    local.queue_position = null;
    onJobTerminal(jobId, local); // also stamps finishedAt for SECTION 12b
    scheduleJobsSessionSave(); // persist the cancelled state (throttled)
    await broadcastJobUpdate(jobId, local);
  }
  return { ok: true, state: data.state || null };
}

/**
 * Build the cached jobs array GET_JOBS serves when the companion server
 * cannot be reached. Prefers the in-memory registry (hydrated from
 * chrome.storage.session by the SECTION 3 IIFE), then falls back to a direct
 * session read. Each row gets its job_id (the registry key) injected so
 * per-row actions such as cancel keep working on stale rows; private
 * "_"-prefixed keys and local bookkeeping fields (savedAt/failures) are
 * stripped so the payload is always plain, serializable, cycle-free data.
 * Session-sourced terminal rows past the FINISHED_JOB_TTL_MS retention
 * window are dropped, matching jobsHydrated's retention rules. Never throws.
 *
 * @returns {Promise<Array<object>>} Possibly empty array of job rows.
 */
async function getCachedJobsArray() {
  const rows = [];
  const pushRecord = (jobId, record) => {
    if (!jobId || !record || typeof record !== 'object') return;
    if (
      record.state === 'finished' ||
      record.state === 'error' ||
      record.state === 'cancelled'
    ) {
      const finishedAt = typeof record.finishedAt === 'number'
        ? record.finishedAt
        : 0;
      if (!finishedAt || Date.now() - finishedAt >= FINISHED_JOB_TTL_MS) {
        return; // retention window passed — same rule as jobsHydrated
      }
    }
    const row = { job_id: jobId };
    for (const key of Object.keys(record)) {
      if (key.charAt(0) === '_') continue; // private keys live server-side
      if (key === 'savedAt' || key === 'failures') continue; // bookkeeping
      row[key] = record[key];
    }
    rows.push(row);
  };
  try {
    try {
      await jobsHydrated; // memory registry now reflects session storage
    } catch (err) {
      /* hydration failure — fall through to the direct read below */
    }
    if (jobs.size) {
      jobs.forEach((record, jobId) => pushRecord(jobId, record));
      return rows;
    }
    if (chrome.storage && chrome.storage.session) {
      const got = await chrome.storage.session.get(SESSION_JOBS_KEY);
      const stored = got && got[SESSION_JOBS_KEY];
      if (stored && typeof stored === 'object') {
        Object.keys(stored).forEach((jobId) => pushRecord(jobId, stored[jobId]));
      }
    }
  } catch (err) {
    /* return whatever was collected — never throw out of a cache read */
  }
  return rows;
}

/**
 * GET_JOBS (v2) — passthrough of GET /jobs (queue view). When the server
 * fetch fails (offline, timeout) or answers something unreadable, hydrate
 * the last known jobs list from chrome.storage.session and answer
 * {ok:true, jobs:<cached>, cached:true, running:false} so the popup shows
 * stale-but-real rows instead of an empty broken queue right after a
 * service-worker restart. An explicit {ok:false,...} business error still
 * passes through unchanged — the server did answer, after all.
 */
async function handleGetJobs() {
  let data = null;
  try {
    data = await serverFetch('/jobs');
  } catch (err) {
    const cached = await getCachedJobsArray();
    if (cached.length) {
      return { ok: true, jobs: cached, cached: true, running: false };
    }
    return errorResponse(err);
  }
  if (!data || typeof data !== 'object') {
    const cached = await getCachedJobsArray();
    if (cached.length) {
      return { ok: true, jobs: cached, cached: true, running: false };
    }
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) {
    return { ok: false, error: data.error || 'Job list is unavailable.' };
  }
  return { ok: true, jobs: Array.isArray(data.jobs) ? data.jobs : [] };
}

/**
 * CLEAR_JOBS (v2.3) — POST /jobs/clear with an empty JSON body '{}'. The
 * server answers {ok:true, cleared:<int>}; pass it straight through. Same
 * fetch/error handling style as CANCEL_JOB: OfflineError/network failures
 * map to errorResponse() ({ok:false, running:false, error:OFFLINE_MESSAGE}),
 * an unreadable body maps to the shared "unreadable response" error, and an
 * explicit {ok:false,...} business error passes through unchanged. Local
 * state is intentionally untouched — the poller reconciles server-dropped
 * jobs on its next /status round.
 */
async function handleClearJobs() {
  let data = null;
  try {
    data = await serverFetch('/jobs/clear', { method: 'POST', body: {} });
  } catch (err) {
    return errorResponse(err);
  }
  if (!data || typeof data !== 'object') {
    return { ok: false, error: 'Companion app returned an unreadable response.' };
  }
  if (data.ok === false) return data;
  return {
    ok: true,
    cleared: typeof data.cleared === 'number' && isFinite(data.cleared)
      ? data.cleared
      : 0,
  };
}

/** OPEN_FOLDER — POST /open-folder, mapped to {ok:true} or an error shape. */
async function handleOpenFolder() {
  try {
    const data = await serverFetch('/open-folder', { method: 'POST' });
    if (!data || typeof data !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    if (data.ok === false) {
      return { ok: false, error: data.error || 'Could not open the downloads folder.' };
    }
    return { ok: true };
  } catch (err) {
    return errorResponse(err);
  }
}

/**
 * GET_SERVER_SETTINGS (v2.1) — GET /settings passthrough. Returns the
 * companion server's download folder plus its custom/default state.
 */
async function handleGetServerSettings() {
  try {
    const data = await serverFetch('/settings');
    if (!data || typeof data !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    if (data.ok === false) return data;
    return { ok: true, serverSettings: data };
  } catch (err) {
    return errorResponse(err);
  }
}

/**
 * SAVE_SERVER_SETTINGS (v2.1) — POST /settings with {"download_dir": ...}.
 * An empty string resets the folder to the server's automatic default
 * (~/Downloads). The server validates + creates the folder and persists it.
 */
async function handleSaveServerSettings(msg) {
  const downloadDir =
    msg && typeof msg.downloadDir === 'string' ? msg.downloadDir : null;
  if (downloadDir === null) return { ok: false, error: 'Missing downloadDir' };
  try {
    const data = await serverFetch('/settings', {
      method: 'POST',
      body: { download_dir: downloadDir },
    });
    if (!data || typeof data !== 'object') {
      return { ok: false, error: 'Companion app returned an unreadable response.' };
    }
    if (data.ok === false) return data;
    return {
      ok: true,
      downloadDir: data.download_dir || null,
      custom: !!data.download_dir_custom,
    };
  } catch (err) {
    return errorResponse(err);
  }
}

/** GET_SETTINGS — merged (defaults-first) snapshot of the stored settings. */
async function handleGetSettings() {
  return { ok: true, settings: await readSettings() };
}

/**
 * SAVE_SETTINGS — shallow-merge the partial settings into the current ones
 * and persist the result under SETTINGS_KEY in chrome.storage.sync.
 */
async function handleSaveSettings(msg) {
  const partial =
    msg && msg.settings && typeof msg.settings === 'object' ? msg.settings : {};
  const merged = await readSettings();
  Object.keys(partial).forEach((key) => {
    // Only defined values overwrite; `undefined` is treated as "not sent".
    if (typeof partial[key] !== 'undefined') merged[key] = partial[key];
  });
  try {
    await chrome.storage.sync.set({ [SETTINGS_KEY]: merged });
  } catch (err) {
    return {
      ok: false,
      error: 'Could not save settings: ' + ((err && err.message) || 'storage error'),
    };
  }
  return { ok: true, settings: merged };
}

/* ==========================================================================
 * SECTION 11 — Message dispatch + the single onMessage listener
 * ========================================================================== */

/**
 * Response shape for a handler that threw. Exact contract wording (v2.3):
 * {ok:false, error:String(exc && exc.message || exc)}.
 */
function handlerExceptionResponse(exc) {
  try {
    return { ok: false, error: String((exc && exc.message) || exc) };
  } catch (err) {
    return { ok: false, error: 'Unexpected error' };
  }
}

/**
 * Run ONE handler invocation inside its own try/catch. Every dispatch case
 * below routes through here, so an exception thrown by any single handler —
 * synchronously during argument handling or asynchronously mid-fetch — is
 * converted into an {ok:false, error:...} response and can never break
 * message dispatch for the other handlers (the bug class where one throwing
 * handler left the panel stuck at "Loading formats...").
 *
 * @param {Function} handler One of the handle* functions in SECTION 10.
 * @param {object} msg The raw request message (may be undefined/null).
 * @returns {Promise<object>} The handler's response, or the error shape.
 */
async function guardedHandler(handler, msg) {
  try {
    return await handler(msg);
  } catch (exc) {
    return handlerExceptionResponse(exc);
  }
}

/**
 * Dispatch a request message to its handler. EVERY case wraps its handler
 * invocation in guardedHandler (its own try/catch per invocation); unknown
 * types (including non-object messages) answer with the contract's exact
 * error string.
 */
async function handleMessage(msg) {
  const type = msg && msg.type;
  switch (type) {
    case 'PING_SERVER':
      return guardedHandler(handlePingServer, msg);
    case 'GET_VIDEO_INFO':
      return guardedHandler(handleGetVideoInfo, msg);
    case 'START_DOWNLOAD':
      return guardedHandler(handleStartDownload, msg);
    case 'GET_STATUS':
      return guardedHandler(handleGetStatus, msg);
    case 'GET_HISTORY':
      return guardedHandler(handleGetHistory, msg);
    case 'START_BATCH':
      return guardedHandler(handleStartBatch, msg);
    case 'CANCEL_JOB':
      return guardedHandler(handleCancelJob, msg);
    case 'GET_JOBS':
      return guardedHandler(handleGetJobs, msg);
    case 'CLEAR_JOBS':
      return guardedHandler(handleClearJobs, msg);
    case 'OPEN_FOLDER':
      return guardedHandler(handleOpenFolder, msg);
    case 'GET_SERVER_SETTINGS':
      return guardedHandler(handleGetServerSettings, msg);
    case 'SAVE_SERVER_SETTINGS':
      return guardedHandler(handleSaveServerSettings, msg);
    case 'GET_SETTINGS':
      return guardedHandler(handleGetSettings, msg);
    case 'SAVE_SETTINGS':
      return guardedHandler(handleSaveSettings, msg);
    default:
      return { ok: false, error: 'Unknown message type' };
  }
}

try {
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    // ALWAYS return true below: every handler is async, so the answer goes
    // out later through sendResponse in the .then/.catch. guardedHandler
    // already converts per-handler exceptions into responses; this wrapper
    // is the final backstop so a sender can never be left hanging (an
    // unanswered sendResponse is what surfaces as "Could not reach the
    // extension background worker").
    try {
      handleMessage(msg)
        .then((response) => {
          try {
            sendResponse(response);
          } catch (err) {
            // Message channel already closed (tab navigated away) — ignore.
          }
        })
        .catch((err) => {
          // Async failure: still answer so senders are never left hanging.
          try {
            sendResponse(errorResponse(err));
          } catch (e) {
            /* channel closed — ignore */
          }
        });
    } catch (err) {
      // Synchronous dispatch failure: answer immediately.
      try {
        sendResponse(errorResponse(err));
      } catch (e) {
        /* ignore */
      }
    }
    // REQUIRED by the contract: keep the channel open for the async response.
    return true;
  });
} catch (err) {
  try {
    console.warn('[YQD] could not register onMessage listener:', err);
  } catch (e) {
    /* ignore */
  }
}

/* ==========================================================================
 * SECTION 12b — chrome.storage.session persistence
 * ==========================================================================
 *
 * MV3 suspends this service worker after roughly 30 s idle, which wipes both
 * in-memory Maps in SECTION 3. chrome.storage.session survives service-worker
 * restarts but is cleared when the browser exits — exactly the lifetime
 * needed here. Both caches are written through below (throttled — a single
 * timer per cache shared across all calls) and re-hydrated at module top in
 * SECTION 3. Every access is guarded because chrome.storage.session only
 * exists on Chrome 102+.
 */

/**
 * Job-record fields worth persisting: exactly what the UI and GET_STATUS
 * consume. Bookkeeping-only fields (e.g. savedAt) are dropped on purpose.
 */
const JOB_SESSION_FIELDS = [
  'state', 'progress', 'speed', 'eta', 'filename', 'title', 'mode',
  'quality', 'url', 'selector', 'subtitle', 'error', 'queue_position',
  'failures', 'filepath', 'subtitle_file', 'createdAt', 'finishedAt',
];

/** Throttle handle for scheduleInfoSessionSave() — a single timer, ever. */
let sessionSaveTimer = null;

/** Throttle handle for scheduleJobsSessionSave() — a single timer, ever. */
let jobsSaveTimer = null;

/**
 * Serialize the job registry into the plain object stored under
 * SESSION_JOBS_KEY: {[jobId]: {...keptFields, savedAt}}.
 *
 * @returns {object} Plain serializable copy of the registry.
 */
function serializeJobsForSession() {
  const payload = {};
  jobs.forEach((job, jobId) => {
    if (!jobId || !job || typeof job !== 'object') return;
    const record = {};
    for (const field of JOB_SESSION_FIELDS) {
      if (typeof job[field] !== 'undefined') record[field] = job[field];
    }
    record.savedAt = Date.now();
    payload[jobId] = record;
  });
  return payload;
}

/**
 * Schedule a throttled write-through of the video-info cache. Called right
 * after infoCache.set(); the actual chrome.storage.session.set() fires 800 ms
 * later so a burst of GET_VIDEO_INFO calls collapses into a single write.
 * Only the 25 newest non-expired entries are kept. Never throws — session
 * persistence is an optimization, not a requirement.
 */
function scheduleInfoSessionSave() {
  if (sessionSaveTimer !== null) return; // a write is already scheduled
  sessionSaveTimer = setTimeout(() => {
    sessionSaveTimer = null;
    try {
      if (!chrome.storage || !chrome.storage.session) return;
      const now = Date.now();
      const fresh = [];
      infoCache.forEach((entry, videoId) => {
        if (
          entry && entry.info &&
          typeof entry.fetchedAt === 'number' &&
          now - entry.fetchedAt < INFO_TTL_MS
        ) {
          fresh.push({ videoId: videoId, entry: entry });
        }
      });
      if (!fresh.length) return;
      // Newest first, then cap the payload at 25 entries.
      fresh.sort((a, b) => b.entry.fetchedAt - a.entry.fetchedAt);
      const payload = {};
      fresh.slice(0, 25).forEach((item) => {
        payload[item.videoId] = { info: item.entry.info, fetchedAt: item.entry.fetchedAt };
      });
      const result = chrome.storage.session.set({ [SESSION_INFO_KEY]: payload });
      if (result && typeof result.catch === 'function') result.catch(() => {});
    } catch (err) {
      // session storage unavailable — the memory-only cache still works
    }
  }, 800);
}

/**
 * Schedule a throttled write-through of the job registry (same single-timer
 * pattern as scheduleInfoSessionSave). Called when jobs are seeded, once per
 * poll tick (not per merged field) and when a job is cancelled locally, so
 * in-flight downloads survive a service-worker suspension.
 */
function scheduleJobsSessionSave() {
  if (jobsSaveTimer !== null) return; // a write is already scheduled
  jobsSaveTimer = setTimeout(() => {
    jobsSaveTimer = null;
    try {
      if (!chrome.storage || !chrome.storage.session) return;
      const payload = serializeJobsForSession();
      const result = chrome.storage.session.set({ [SESSION_JOBS_KEY]: payload });
      if (result && typeof result.catch === 'function') result.catch(() => {});
    } catch (err) {
      // session storage unavailable — the memory-only registry still works
    }
  }, 800);
}

/* ==========================================================================
 * SECTION 12c — Auto-reconnect: reload YouTube tabs on install/update
 * ==========================================================================
 *
 * WHY: after this extension is installed or updated, YouTube tabs that were
 * already open keep running the OLD content script (or none at all). Those
 * orphaned pages can never reach the new service worker, so every download
 * attempt fails with "Could not reach the extension background worker" until
 * the user manually reloads the page. Reloading every open YouTube tab here
 * re-injects the content script, which permanently fixes that orphaned state
 * instead of telling the user to reload manually.
 *
 * MV3 requirement: this listener is registered at TOP LEVEL (never inside
 * another async callback) so Chrome reliably delivers the event.
 */
try {
  chrome.runtime.onInstalled.addListener(async (details) => {
    try {
      if (!details || (details.reason !== 'install' && details.reason !== 'update')) {
        return;
      }
      if (!chrome.tabs || typeof chrome.tabs.query !== 'function') return;
      const tabs = await chrome.tabs.query({ url: 'https://www.youtube.com/*' });
      if (!Array.isArray(tabs)) return;
      for (const tab of tabs) {
        try {
          if (!tab || typeof tab.id !== 'number') continue;
          const result = chrome.tabs.reload(tab.id);
          // reload() answers with a promise when no callback is passed —
          // swallow rejections (tab closed mid-reload, discarded tab, ...).
          if (result && typeof result.catch === 'function') result.catch(() => {});
        } catch (err) {
          // Synchronous failure (tab already gone) — skip this tab.
        }
      }
    } catch (err) {
      // Query failed (rare) — reconnect is best-effort; never surface here.
    }
  });
} catch (err) {
  try {
    console.warn('[YQD] could not register onInstalled listener:', err);
  } catch (e) {
    /* ignore */
  }
}

/* ==========================================================================
 * SECTION 12 — Quiet startup health probe
 * ========================================================================== */

/**
 * On worker startup, quietly check whether the companion server is up.
 * Result is intentionally unused — this probe exists only to warm up the
 * connection and must NEVER produce error spam when the server is offline.
 */
(async function quietStartupProbe() {
  try {
    await serverFetch('/health', {}, STARTUP_PROBE_TIMEOUT_MS);
    // Server reachable: nothing else to do here. Polling starts on demand
    // as soon as the first download is started.
  } catch (err) {
    // Offline at startup: stay completely silent (no console/badge noise).
  }
})();
