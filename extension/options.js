/**
 * options.js - settings page logic for YouTube Quality Downloader.
 *
 * Loads current settings via GET_SETTINGS, saves changes via
 * SAVE_SETTINGS (partial settings object, merged by the background),
 * and offers a PING_SERVER connection test - all through the message
 * protocol defined in CONTRACT.md.
 */

'use strict';

/* ------------------------------------------------------------------ */
/* Constants                                                           */
/* ------------------------------------------------------------------ */

/**
 * Factory defaults. Must match CONTRACT.md and background.js:
 * defaultQuality '720p', defaultMode 'video', showPageButton true,
 * showQuickButton true (v2.3: the two on-page buttons are toggled
 * separately), notify true, subtitleLang '' (v2: no subtitles by default).
 */
const DEFAULT_SETTINGS = {
  defaultQuality: '720p',
  defaultMode: 'video',
  showPageButton: true,
  showQuickButton: true,
  notify: true,
  subtitleLang: '',
};

/** Max time (ms) to wait for a background response before giving up. */
const DEFAULT_TIMEOUT_MS = 15000;

/**
 * Retry delays for an undefined sendMessage response (service worker was
 * asleep/restarting). v2.1: two retries with growing delays instead of one.
 */
const RETRY_DELAYS_MS = [300, 1000];

/** How long "Saved" / "Defaults restored" feedback stays visible. */
const FEEDBACK_MS = 2000;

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
/* Messaging helpers (same retry rule as popup.js)                     */
/* ------------------------------------------------------------------ */

/**
 * Single sendMessage attempt. Resolves with the response object, or with
 * `undefined` when there was no response (service worker asleep) or the
 * message channel errored.
 *
 * Note: this duplicates the popup.js helper on purpose - the options page
 * is a separate document/context and no shared script file exists in this
 * task's file list.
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
        // Reading chrome.runtime.lastError marks it as "checked".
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
 * Send a message with the retry rule: if the response is undefined, retry
 * after each delay in RETRY_DELAYS_MS; if still undefined, resolve with an
 * explicit error object so callers can always read res.ok.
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

/** send() plus a hard timeout so the page never hangs. */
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
/* Settings <-> form                                                   */
/* ------------------------------------------------------------------ */

/** True when `value` is one of the <option> values of `selectEl`. */
function optionExists(selectEl, value) {
  return Array.from(selectEl.options).some((opt) => opt.value === value);
}

/** Populate the form controls from a settings object. */
function populate(settings) {
  const s = settings || DEFAULT_SETTINGS;

  const quality = $('defaultQuality');
  quality.value = optionExists(quality, s.defaultQuality)
    ? s.defaultQuality
    : DEFAULT_SETTINGS.defaultQuality;

  const mode = $('defaultMode');
  mode.value = optionExists(mode, s.defaultMode)
    ? s.defaultMode
    : DEFAULT_SETTINGS.defaultMode;

  $('showPageButton').checked = !!s.showPageButton;
  // v2.3: the Quick download bolt has its own toggle (default visible).
  $('showQuickButton').checked = s.showQuickButton !== false;
  $('notify').checked = !!s.notify;

  const sub = $('subtitleLang');
  sub.value = optionExists(sub, s.subtitleLang || '')
    ? (s.subtitleLang || '')
    : DEFAULT_SETTINGS.subtitleLang;
}

/** Read the form controls back into a settings object (the "partial"). */
function collectSettings() {
  return {
    defaultQuality: $('defaultQuality').value,
    defaultMode: $('defaultMode').value,
    subtitleLang: $('subtitleLang').value,
    showPageButton: $('showPageButton').checked,
    showQuickButton: $('showQuickButton').checked,
    notify: $('notify').checked,
  };
}

/** Fetch current settings and populate the form. */
async function loadSettings() {
  const res = await send({ type: 'GET_SETTINGS' });
  if (res && res.ok && res.settings) {
    populate(res.settings);
  } else {
    // Background unavailable or storage empty -> show defaults.
    populate(DEFAULT_SETTINGS);
    showFeedback('Could not load saved settings - defaults shown.', true);
  }
}

/**
 * v2.1: fetch the companion server's download folder and fill the field.
 * A custom folder is shown as text; the automatic default stays empty and
 * shows the resolved path as the placeholder. Quietly tolerates a stopped
 * companion app (the connection test explains what to do).
 */
async function loadServerSettings() {
  const input = $('downloadDir');
  const res = await sendWithTimeout({ type: 'GET_SERVER_SETTINGS' });
  if (res && res.ok && res.serverSettings && typeof res.serverSettings === 'object') {
    const settings = res.serverSettings;
    if (settings.download_dir_custom && settings.download_dir) {
      input.value = settings.download_dir;
      input.placeholder = 'Default: your Downloads folder';
    } else {
      input.value = '';
      input.placeholder = settings.download_dir
        ? 'Default: ' + settings.download_dir
        : 'Default: your Downloads folder';
    }
  } else {
    input.placeholder = 'Companion app not running - start it first';
  }
}

/**
 * v2.1: push the download-folder field to the companion server.
 * Empty input resets the folder to the automatic default.
 * Returns true on success (or when the server is unreachable - the caller
 * surfaces that separately through the connection test).
 */
async function saveDownloadFolder() {
  const value = String($('downloadDir').value || '').trim();
  const res = await sendWithTimeout({
    type: 'SAVE_SERVER_SETTINGS',
    downloadDir: value,
  });
  if (res && res.ok) {
    // Normalize what is shown (server resolves relative paths etc.).
    if (res.custom && res.downloadDir) {
      $('downloadDir').value = res.downloadDir;
    } else {
      $('downloadDir').value = '';
      $('downloadDir').placeholder = res.downloadDir
        ? 'Default: ' + res.downloadDir
        : 'Default: your Downloads folder';
    }
    // v2.2: the connection-test line shows the old folder - refresh it.
    if (res.downloadDir && lastHealth) {
      lastHealth.downloads_dir = res.downloadDir;
      renderConnectedLine(lastHealth);
    }
    return true;
  }
  return false;
}

/* ------------------------------------------------------------------ */
/* Feedback + connection test                                          */
/* ------------------------------------------------------------------ */

let feedbackTimer = null;

// v2.2: last /health payload seen by the connection test, so a successful
// folder save can refresh the "saves to ..." part of the test line.
let lastHealth = null;

/** Show short feedback next to the Save button ("Saved", errors, ...). */
function showFeedback(text, isError) {
  const el = $('saveFeedback');
  el.textContent = text;
  el.classList.toggle('err', !!isError);
  clearTimeout(feedbackTimer);
  feedbackTimer = setTimeout(() => {
    el.textContent = '';
    el.classList.remove('err');
  }, FEEDBACK_MS);
}

/**
 * v2.2: the ffmpeg part of the connection line, built from the richer
 * ffmpeg_status / ffmpeg_progress fields (falls back to the plain boolean
 * with companion servers that do not send them yet).
 */
function ffmpegStatusText(health) {
  const status = health.ffmpeg_status || (health.ffmpeg ? 'ready' : 'unknown');
  if (status === 'fetching') {
    const pct = health.ffmpeg_progress == null
      ? '...'
      : Math.round(health.ffmpeg_progress);
    return 'installing (' + pct + '%)';
  }
  if (status === 'failed') return 'auto-install failed - see README';
  if (status === 'disabled') return 'no (auto-install disabled)';
  return health.ffmpeg ? 'yes' : 'no';
}

/** Render the "Connected ..." test line from a /health payload. */
function renderConnectedLine(health) {
  const out = $('testResult');
  const ytdlp = health.yt_dlp || health.version || 'unknown';
  const ffmpeg = ffmpegStatusText(health);
  const dir = health.downloads_dir || 'unknown';
  // yt-dlp needs a JavaScript runtime (Deno by default) for the best
  // availability of high qualities; surface it so users can act.
  const js = health.js_runtime
    ? 'JS runtime: ' + health.js_runtime
    : 'JS runtime: none (install Deno from deno.com for best quality availability)';
  // v2: surface an outdated yt-dlp compared to the latest PyPI release.
  const update = health.ytdlp_outdated && health.ytdlp_latest
    ? ' - UPDATE AVAILABLE: ' + health.ytdlp_latest + ' (run update_ytdlp.bat / update_ytdlp.sh)'
    : '';
  out.className = 'test-result ok';
  out.textContent = 'Connected - yt-dlp ' + ytdlp + update + ', ffmpeg: ' + ffmpeg + ', ' + js + ', saves to ' + dir;
}

/** Run PING_SERVER and render the human-readable result line. */
async function testConnection() {
  const out = $('testResult');
  out.className = 'test-result pending';
  out.textContent = 'Checking server...';

  const res = await sendWithTimeout({ type: 'PING_SERVER' });

  if (res && res.ok && res.running) {
    lastHealth = res.health && typeof res.health === 'object' ? res.health : {};
    renderConnectedLine(lastHealth);
  } else {
    lastHealth = null;
    out.className = 'test-result err';
    out.textContent = 'Not running - start start_server.sh / start_server.bat first';
  }
}

/* ------------------------------------------------------------------ */
/* Button handlers                                                     */
/* ------------------------------------------------------------------ */

function wireHandlers() {
  // Save settings: send the partial fields, show "Saved" for 2 seconds.
  // v2.1: the download-folder field is saved to the companion server too.
  $('saveBtn').addEventListener('click', async () => {
    const btn = $('saveBtn');
    btn.disabled = true;
    const res = await sendWithTimeout({
      type: 'SAVE_SETTINGS',
      settings: collectSettings(),
    });
    let folderOk = null;
    if (res && res.ok) {
      folderOk = await saveDownloadFolder();
    }
    btn.disabled = false;
    if (res && res.ok && folderOk === true) {
      showFeedback('Saved', false);
    } else if (res && res.ok && folderOk === false) {
      showFeedback('Settings saved - but the folder could not be changed (is the companion app running?)', true);
    } else {
      showFeedback('Save failed: ' + ((res && res.error) || 'unknown error'), true);
    }
  });

  // Connection test: ping the companion server via the background.
  $('testBtn').addEventListener('click', testConnection);

  // v2.1: open the companion app's download folder in the file manager.
  $('openFolderBtn').addEventListener('click', async () => {
    const res = await sendWithTimeout({ type: 'OPEN_FOLDER' });
    if (!(res && res.ok)) {
      showFeedback((res && res.error) || 'Could not open the folder.', true);
    }
  });

  // Restore defaults: save DEFAULT_SETTINGS and repaint the form.
  $('restoreBtn').addEventListener('click', async () => {
    const btn = $('restoreBtn');
    btn.disabled = true;
    const res = await sendWithTimeout({
      type: 'SAVE_SETTINGS',
      settings: Object.assign({}, DEFAULT_SETTINGS),
    });
    btn.disabled = false;
    if (res && res.ok) {
      populate(Object.assign({}, DEFAULT_SETTINGS));
      // Also reset the folder field to the automatic default.
      $('downloadDir').value = '';
      await loadServerSettings();
      showFeedback('Defaults restored', false);
    } else {
      showFeedback('Restore failed: ' + ((res && res.error) || 'unknown error'), true);
    }
  });
}

/* ------------------------------------------------------------------ */
/* Boot (script is loaded at the end of <body>, DOM is ready)          */
/* ------------------------------------------------------------------ */

populate(DEFAULT_SETTINGS); // paint defaults instantly
wireHandlers();
loadSettings();             // then load the real saved settings
loadServerSettings();       // v2.1: fill the download-folder field
