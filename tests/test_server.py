"""Offline unit tests for the local companion server (server/server.py).

These tests NEVER touch the network and NEVER invoke the real yt-dlp. At
import time a stub `yt_dlp` package is installed into sys.modules BEFORE
server.py is imported, so the server runs against a fully deterministic
fake: extraction returns a fixed info dict and "downloading" instantly
produces a dummy file in the server's DOWNLOADS_DIR. All HTTP calls go
through Flask's test client (no socket is opened).

Run from the project root with any of:
    python -m unittest tests.test_server -v
    python -m unittest discover -s tests -v
    python tests/test_server.py
"""

import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import types
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
SERVER_PATH = PROJECT_ROOT / "server" / "server.py"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# v2.2: server.py auto-installs FFmpeg when none is found. The offline tests
# must never touch the network, so opt out BEFORE server.py is imported.
os.environ["YQD_AUTO_FFMPEG"] = "0"

# 11-character id on purpose: real YouTube ids are 11 chars, and the server
# relies on that to locate the 'Title [id].mp4' output file on disk.
VIDEO_ID = "abc123def45"
YT_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
BAD_URL = "https://example.com/not-a-youtube-video"

# Fake info dict returned by the stubbed yt_dlp.YoutubeDL.extract_info().
FAKE_INFO = {
    "id": VIDEO_ID,
    "title": "Test Video",
    "duration": 100,
    "uploader": "Chan",
    "thumbnail": "x.jpg",
    "webpage_url": YT_URL,
    "subtitles": {
        "en": [{"ext": "vtt", "url": "https://offline.stub/en.vtt"}],
        "hi": [{"ext": "vtt", "url": "https://offline.stub/hi.vtt"}],
    },
    "formats": [
        {
            "format_id": "v1080",
            "ext": "mp4",
            "vcodec": "avc1",
            "acodec": "none",
            "height": 1080,
            "fps": 30,
            "tbr": 4000,
            "filesize": 10_000_000,
            "url": "https://offline.stub/v1080",
        },
        {
            "format_id": "v720",
            "ext": "mp4",
            "vcodec": "avc1",
            "acodec": "none",
            "height": 720,
            "fps": 30,
            "tbr": 2000,
            "filesize": 5_000_000,
            "url": "https://offline.stub/v720",
        },
        {
            "format_id": "a1",
            "ext": "m4a",
            "vcodec": "none",
            "acodec": "mp4a",
            "tbr": 128,
            "filesize": 1_000_000,
            "url": "https://offline.stub/a1",
        },
    ],
}


# Fake flat-playlist dict returned when extract_flat is requested (v2).
FAKE_PLAYLIST = {
    "_type": "playlist",
    "id": "PLtest",
    "title": "Test Playlist",
    "entries": [
        {
            "_type": "url",
            "id": f"abc123def4{i}",
            "title": f"Playlist video {i}",
            "url": f"https://www.youtube.com/watch?v=abc123def4{i}",
            "duration": 60 + i,
        }
        for i in range(3)
    ],
}


_STUB_STATE = {
    "fail_without_clients": None,
    "delay_seconds": 0.0,
    "degrade_first_call": False,   # v2.1: first extraction returns a stub list
    "_degraded_served": False,
}


class _StubYoutubeDL:
    """Drop-in replacement for yt_dlp.YoutubeDL used by the offline tests.

    extract_info() always returns FAKE_INFO; download() fires the standard
    yt-dlp progress-hook events (downloading, finished) and writes dummy
    output files, so the server's job pipeline can run end to end offline.

    When _STUB_STATE['fail_without_clients'] is a set of client names, calls
    WITHOUT one of those clients in opts['extractor_args'] raise
    DownloadError('This video is not available') - simulating YouTube
    refusing the default player clients - and succeed when one of them is
    present. This exercises the server's player-client fallback chain.
    """

    def __init__(self, opts=None):
        self.opts = dict(opts or {})
        self._hooks = list(self.opts.get("progress_hooks") or [])
        self.requested_urls = []

    def _maybe_refuse(self):
        """Raise the availability error unless a working client was chosen."""
        required = _STUB_STATE.get("fail_without_clients")
        if not required:
            return
        extractor_args = self.opts.get("extractor_args") or {}
        clients = (extractor_args.get("youtube") or {}).get("player_client") or []
        if not any(client in required for client in clients):
            utils_mod = sys.modules.get("yt_dlp.utils")
            error_cls = getattr(utils_mod, "DownloadError", RuntimeError)
            raise error_cls(
                f"ERROR: [youtube] {VIDEO_ID}: This video is not available"
            )

    # Real yt_dlp.YoutubeDL supports the context manager protocol, and the
    # server uses it ("with yt_dlp.YoutubeDL(opts) as ydl:").
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False  # never suppress exceptions

    def close(self):
        return None

    def add_progress_hook(self, hook):
        self._hooks.append(hook)

    def extract_info(self, url, download=True, **kwargs):
        self._maybe_refuse()
        # v2.1: optionally answer the FIRST call with a degraded format list
        # (only 360p) to exercise the server's degraded-client fall-through.
        if _STUB_STATE.get("degrade_first_call") and not _STUB_STATE.get("_degraded_served"):
            _STUB_STATE["_degraded_served"] = True
            degraded = dict(FAKE_INFO)
            degraded["formats"] = [
                dict(f, height=360) if f.get("vcodec") != "none" else dict(f)
                for f in FAKE_INFO["formats"]
            ]
            return degraded
        # v2: playlist requests pass 'extract_flat' - answer with the flat
        # playlist instead of the single-video info dict.
        if self.opts.get("extract_flat"):
            return dict(FAKE_PLAYLIST)
        return dict(FAKE_INFO)

    def download(self, url_list):
        if isinstance(url_list, str):
            url_list = [url_list]
        self._maybe_refuse()
        self.requested_urls.extend(url_list)

        # v2.3: the server's subtitle-sidecar pass runs yt-dlp with
        # skip_download + writesubtitles - yt-dlp then only fetches the
        # caption file. Mimic that: write the sidecar next to the video and
        # stop (no video file, no progress events).
        if self.opts.get("skip_download") and self.opts.get("writesubtitles"):
            server_module = sys.modules.get("server")
            downloads_dir = getattr(server_module, "DOWNLOADS_DIR", None)
            target = (pathlib.Path(downloads_dir) if downloads_dir
                      else pathlib.Path.cwd())
            target.mkdir(parents=True, exist_ok=True)
            langs = self.opts.get("subtitleslangs") or ["en"]
            sidecar = target / f"Test Video [{VIDEO_ID}].{langs[0]}.srt"
            sidecar.write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\noffline stub caption",
                encoding="utf-8",
            )
            return 0

        # v2: simulate a long transfer so cancellation can be tested.
        delay = _STUB_STATE.get("delay_seconds") or 0.0
        if delay:
            time.sleep(delay)

        # Standard yt-dlp "downloading" progress event.
        downloading_event = {
            "status": "downloading",
            "downloaded_bytes": 500,
            "total_bytes": 1000,
            "speed": 256.0,
            "eta": 2,
            "filename": "x.mp4",
        }
        for hook in self._hooks:
            hook(downloading_event)

        # Locate the server's downloads directory. The server module is read
        # lazily via sys.modules because DOWNLOADS_DIR only exists after
        # server.py has been imported.
        server_module = sys.modules.get("server")
        downloads_dir = getattr(server_module, "DOWNLOADS_DIR", None)
        target = pathlib.Path(downloads_dir) if downloads_dir else pathlib.Path.cwd()
        target.mkdir(parents=True, exist_ok=True)

        # The dummy output file the server expects, named after the video
        # using yt-dlp's '<title> [<id>].<ext>' convention.
        out_file = target / f"Test Video [{VIDEO_ID}].mp4"
        out_file.write_text("offline stub payload", encoding="utf-8")

        # Defensive duplicate named like the hook event's filename: some
        # server implementations verify the file reported by the finished
        # event before flipping the job state.
        event_file = target / "x.mp4"
        event_file.write_text("offline stub payload", encoding="utf-8")

        # Standard yt-dlp "finished" progress event.
        for hook in self._hooks:
            hook({"status": "finished", "filename": "x.mp4"})
        return 0


def _install_ytdlp_stub():
    """Replace yt_dlp in sys.modules with an offline stub.

    Must run BEFORE server.py is imported so the server can never pull in
    the real, network-bound yt-dlp during CI.
    """
    stub = types.ModuleType("yt_dlp")
    stub.__version__ = "0-test"
    stub.__path__ = []  # mark as a package so submodule imports resolve
    stub.YoutubeDL = _StubYoutubeDL

    utils = types.ModuleType("yt_dlp.utils")

    class YoutubeDLError(Exception):
        """Stub for yt_dlp.utils.YoutubeDLError (common base class)."""

    class DownloadError(YoutubeDLError):
        """Stub for yt_dlp.utils.DownloadError."""

    class ExtractorError(YoutubeDLError):
        """Stub for yt_dlp.utils.ExtractorError."""

    utils.YoutubeDLError = YoutubeDLError
    utils.DownloadError = DownloadError
    utils.ExtractorError = ExtractorError

    version = types.ModuleType("yt_dlp.version")
    version.__version__ = "0-test"

    stub.utils = utils
    stub.version = version

    sys.modules["yt_dlp"] = stub
    sys.modules["yt_dlp.utils"] = utils
    sys.modules["yt_dlp.version"] = version
    return stub


_install_ytdlp_stub()


def _load_server_module():
    """Import server/server.py by file path. Returns (module, error_string)."""
    if not SERVER_PATH.exists():
        return None, f"server.py not found at {SERVER_PATH}"
    spec = importlib.util.spec_from_file_location("server", SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["server"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - surface any import failure
        sys.modules.pop("server", None)
        return None, f"importing server.py failed: {exc!r}"
    return module, None


def _find_flask_app(module):
    """Return the Flask app exposed by the server module, if any."""
    try:
        from flask import Flask
    except ImportError:
        return None
    app = getattr(module, "app", None)
    if isinstance(app, Flask):
        return app
    for value in vars(module).values():
        if isinstance(value, Flask):
            return value
    return None


SERVER_MODULE, SERVER_IMPORT_ERROR = _load_server_module()


class ServerApiTests(unittest.TestCase):
    """HTTP-level tests against the Flask test client (fully offline)."""

    @classmethod
    def setUpClass(cls):
        if SERVER_MODULE is None:
            raise unittest.SkipTest(
                "server.py is not importable yet (parallel build): "
                f"{SERVER_IMPORT_ERROR}"
            )
        app = _find_flask_app(SERVER_MODULE)
        if app is None:
            raise unittest.SkipTest("server.py does not expose a Flask app")
        app.config["TESTING"] = True
        cls.server = SERVER_MODULE
        cls.client = app.test_client()

    # -- 1. health ---------------------------------------------------------

    def test_health_ok_and_ffmpeg_key(self):
        resp = self.client.get("/health")
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "/health must return JSON")
        self.assertTrue(data.get("ok"), f"health not ok: {data}")
        self.assertIn("ffmpeg", data, "health payload must include ffmpeg key")

    # -- 2. formats --------------------------------------------------------

    def test_formats_lists_qualities_sorted_desc(self):
        resp = self.client.post("/formats", json={"url": YT_URL})
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "/formats must return JSON")
        self.assertTrue(data.get("ok"), f"/formats failed: {data}")

        heights = [
            f.get("height") for f in data.get("formats", []) if f.get("height")
        ]
        self.assertIn(1080, heights, f"1080p missing: {heights}")
        self.assertIn(720, heights, f"720p missing: {heights}")
        self.assertEqual(
            heights, sorted(heights, reverse=True), "formats must be height DESC"
        )

        self.assertIn("audio", data, "/formats must include an audio list")
        self.assertIsInstance(data["audio"], list)

        # With ffmpeg the contract prescribes merged selectors
        # (bestvideo[height<=1080]+bestaudio); without it the server falls
        # back to progressive-only selectors (best[height<=1080]/best).
        selectors = [f.get("selector", "") for f in data.get("formats", [])]
        merged = any("bestvideo[height<=1080]+bestaudio" in s for s in selectors)
        progressive = any("best[height<=1080]" in s for s in selectors)
        if data.get("ffmpeg"):
            self.assertTrue(
                merged, f"expected merged 1080p selector, got: {selectors}"
            )
        else:
            self.assertTrue(
                merged or progressive, f"no 1080p selector found: {selectors}"
            )

    # -- 3. URL validation --------------------------------------------------

    def test_formats_rejects_non_youtube_url(self):
        resp = self.client.post("/formats", json={"url": BAD_URL})
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "/formats must return JSON")
        self.assertFalse(data.get("ok"), "non-YouTube URLs must be rejected")

    # -- 3b. player-client fallback chain ------------------------------------

    def test_player_client_fallback_rescues_unavailable_videos(self):
        """A refused client is skipped; android must rescue the video.

        v2.1 order: android/ios is tried FIRST (fastest client). The stub
        raises 'This video is not available' unless the opts carry android in
        player_client, so the first attempt must succeed and the server must
        cache the winning client for the video. /formats and /download must
        both still succeed.
        """
        server = self.server
        _STUB_STATE["fail_without_clients"] = {"android"}
        server._info_cache_clear()  # v2.1: bypass the /formats payload cache
        try:
            fmts = self.client.post("/formats", json={"url": YT_URL})
            data = fmts.get_json(silent=True) or {}
            self.assertTrue(
                data.get("ok"),
                f"/formats must succeed via client fallback: {data}",
            )

            hint = server._CLIENT_HINTS.get(VIDEO_ID)
            self.assertIsNotNone(hint, "winning client must be cached")
            hint_clients = (hint.get("youtube") or {}).get("player_client") or []
            self.assertIn(
                "android", hint_clients,
                f"cached hint must contain android, got: {hint}",
            )

            # The hint also reorders future attempts so the winning client
            # is tried first (skipping the default attempt entirely).
            attempts = server._client_attempts(VIDEO_ID)
            self.assertEqual(
                attempts[0], hint,
                "cached hint must be tried first",
            )

            # And a download started now must reach 'finished'.
            payload = {
                "url": YT_URL,
                "selector": "best[height<=1080]/best",
                "mode": "video",
                "quality": "1080p",
                "title": "Test Video",
            }
            start = self.client.post("/download", json=payload)
            start_data = start.get_json(silent=True) or {}
            self.assertTrue(start_data.get("ok"),
                            f"download start failed: {start_data}")
            job_id = start_data["job_id"]

            deadline = time.time() + 5.0
            status = {}
            while time.time() < deadline:
                poll = self.client.get(f"/status/{job_id}")
                status = poll.get_json(silent=True) or {}
                if status.get("state") in ("finished", "error"):
                    break
                time.sleep(0.1)
            self.assertEqual(
                status.get("state"), "finished",
                f"download must succeed via fallback; last status: {status}",
            )
        finally:
            _STUB_STATE["fail_without_clients"] = None
            server._CLIENT_HINTS.clear()
            server._info_cache_clear()

    # -- 3b-2. v2.1: android-first order + degraded fall-through --------------

    def test_fallback_order_android_first(self):
        """android/ios must be the FIRST client (fast 'Loading video info')."""
        fallbacks = self.server._CLIENT_FALLBACKS
        self.assertEqual(
            (fallbacks[0].get("youtube") or {}).get("player_client"),
            ["android", "ios"],
            f"android/ios must come first, got: {fallbacks[0]}",
        )
        self.assertIsNone(
            fallbacks[1],
            "yt-dlp defaults must be the second attempt",
        )

    def test_degraded_client_answer_falls_through_to_better_client(self):
        """A client answering with only tiny heights must not end the chain.

        The first extraction returns a stub list (max height 360p); the
        server must keep looking and return the full 1080p list from the
        next client instead of showing a stripped-down quality menu.
        """
        server = self.server
        server._info_cache_clear()
        _STUB_STATE["degrade_first_call"] = True
        try:
            resp = self.client.post("/formats", json={"url": YT_URL})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"/formats failed: {data}")
            heights = [f.get("height") for f in data.get("formats", [])]
            self.assertIn(
                1080, heights,
                f"degraded first answer must fall through to the full list: {heights}",
            )
        finally:
            _STUB_STATE["degrade_first_call"] = False
            _STUB_STATE["_degraded_served"] = False
            server._info_cache_clear()

    def test_degraded_detection_helpers(self):
        """_is_degraded_extraction: no formats / tiny max height => degraded."""
        is_deg = self.server._is_degraded_extraction
        self.assertTrue(is_deg(None))
        self.assertTrue(is_deg({}))
        self.assertTrue(is_deg({"formats": []}))
        self.assertTrue(is_deg({"formats": [{"height": 360, "vcodec": "avc"}]}))
        self.assertFalse(is_deg({"formats": [{"height": 720, "vcodec": "avc"}]}))
        self.assertEqual(self.server._max_height_of(
            {"formats": [{"height": 1080}, {"height": 720}]}), 1080)

    # -- 3c. Shorts / youtu.be / live URL support -----------------------------

    def test_formats_accepts_shorts_shortlink_and_live_urls(self):
        """Shorts, youtu.be and /live/ URLs must be accepted like watch URLs."""
        for url in (
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
            f"https://youtu.be/{VIDEO_ID}",
            f"https://www.youtube.com/live/{VIDEO_ID}",
        ):
            with self.subTest(url=url):
                resp = self.client.post("/formats", json={"url": url})
                data = resp.get_json(silent=True) or {}
                self.assertTrue(
                    data.get("ok"),
                    f"/formats must accept {url}: {data}",
                )
                self.assertEqual(data.get("video_id"), VIDEO_ID)

    # -- 3d. v2: subtitles, playlists, batches, cancellation, audio ---------

    def test_formats_response_includes_subtitles(self):
        resp = self.client.post("/formats", json={"url": YT_URL})
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/formats failed: {data}")
        subs = data.get("subtitles")
        self.assertIsInstance(subs, list, "response must include a subtitles list")
        langs = [s.get("lang") for s in subs]
        self.assertIn("en", langs, f"manual 'en' subtitle missing: {subs}")
        self.assertIn("hi", langs, f"manual 'hi' subtitle missing: {subs}")

    # -- 3e. v2.1: real size estimates ---------------------------------------

    def test_formats_includes_size_estimates(self):
        """Every quality row must carry a size in MB (no more 'size n/a').

        FAKE_INFO gives exact file sizes for the streams and duration=100 s,
        so: 1080p video = 10 MB + 1 MB audio = 11 MB (merged, not estimated);
        MP3 sizes are estimated from the TARGET bitrate (320 > 192 > 128);
        WAV from the PCM rate; Opus/M4A/Original reuse the source size.
        """
        server = self.server
        server._info_cache_clear()
        resp = self.client.post("/formats", json={"url": YT_URL})
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/formats failed: {data}")

        top = (data.get("formats") or [{}])[0]
        self.assertEqual(top.get("height"), 1080)

        by_q = {a["quality"]: a for a in data.get("audio", [])}

        def close(actual, expected, label):
            self.assertIsNotNone(actual, f"{label} must have a size")
            self.assertAlmostEqual(
                actual, expected, places=1,
                msg=f"{label} size {actual} != expected {expected}",
            )

        if data.get("ffmpeg"):
            close(top.get("filesize_mb"), 11.0, "1080p merged")
            self.assertFalse(top.get("size_estimated"),
                             "exact file sizes must not be flagged estimated")
            close(by_q["MP3 320kbps"].get("filesize_mb"), 4.0, "MP3 320")
            close(by_q["MP3 192kbps"].get("filesize_mb"), 2.4, "MP3 192")
            close(by_q["MP3 128kbps"].get("filesize_mb"), 1.6, "MP3 128")
            self.assertGreater(by_q["MP3 320kbps"]["filesize_mb"],
                               by_q["MP3 192kbps"]["filesize_mb"])
            self.assertGreater(by_q["MP3 192kbps"]["filesize_mb"],
                               by_q["MP3 128kbps"]["filesize_mb"])
            self.assertTrue(by_q["MP3 320kbps"].get("size_estimated"))
            close(by_q["WAV (lossless)"].get("filesize_mb"), 17.6, "WAV")
            close(by_q["Opus"].get("filesize_mb"), 1.0, "Opus (source)")
        else:
            close(top.get("filesize_mb"), 10.0, "1080p progressive")
        close(by_q["Original audio (m4a)"].get("filesize_mb"), 1.0,
              "Original audio (source)")

        # Bitrate-only estimate: tbr in kbps * 125 (bytes/s) * duration.
        self.assertEqual(server._estimate_bytes({"tbr": 2000}, 100), 25_000_000)
        self.assertIsNone(server._estimate_bytes({"tbr": 2000}, None))
        self.assertIsNone(server._estimate_bytes({}, 100))

    def test_formats_skips_storyboard_pseudo_formats(self):
        """Storyboard thumbnail strips (90p mhtml) must not become buttons."""
        info = {
            "id": VIDEO_ID,
            "title": "Test Video",
            "duration": 60,
            "formats": [
                {"format_id": "sb0", "ext": "mhtml", "vcodec": "none",
                 "acodec": "none", "height": 90, "format_note": "storyboard",
                 "url": "https://offline.stub/sb0"},
                {"format_id": "v720", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 720, "tbr": 1000,
                 "url": "https://offline.stub/v720"},
            ],
        }
        formats, _audio = self.server._build_formats(info, False)
        heights = [f["height"] for f in formats]
        self.assertNotIn(90, heights, f"storyboard leaked into the list: {heights}")
        self.assertEqual(heights, [720])

    def test_formats_playlist_mode_lists_entries(self):
        resp = self.client.post(
            "/formats",
            json={"url": "https://www.youtube.com/playlist?list=PLtest",
                  "playlist": True},
        )
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"playlist /formats failed: {data}")
        self.assertTrue(data.get("playlist"), "payload must flag playlist=True")
        self.assertEqual(data.get("count"), 3)
        entries = data.get("entries") or []
        self.assertEqual(len(entries), 3)
        first = entries[0]
        for key in ("video_id", "title", "url"):
            self.assertIn(key, first, f"playlist entry missing {key}: {first}")

    def test_batch_download_queues_and_finishes_all(self):
        payload = {
            "urls": [YT_URL, YT_URL, YT_URL],
            "selector": "best[height<=1080]/best",
            "mode": "video",
            "quality": "1080p",
            "title": "Test Video",
        }
        resp = self.client.post("/download", json=payload)
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"batch download failed: {data}")
        job_ids = data.get("job_ids") or []
        self.assertEqual(len(job_ids), 3, f"expected 3 jobs: {data}")
        self.assertEqual(data.get("count"), 3)
        # Backwards compat: single job_id is still present.
        self.assertEqual(data.get("job_id"), job_ids[0])

        deadline = time.time() + 8.0
        states = {}
        while time.time() < deadline:
            states = {}
            for job_id in job_ids:
                poll = self.client.get(f"/status/{job_id}")
                states[job_id] = (poll.get_json(silent=True) or {}).get("state")
            if all(s == "finished" for s in states.values()):
                break
            time.sleep(0.1)
        self.assertEqual(
            set(states.values()), {"finished"},
            f"all batch jobs must finish; last states: {states}",
        )

    def test_cancel_running_job_marks_cancelled(self):
        server = self.server
        _STUB_STATE["delay_seconds"] = 3.0
        try:
            start = self.client.post("/download", json={
                "url": YT_URL,
                "selector": "best[height<=1080]/best",
                "mode": "video",
                "quality": "1080p",
                "title": "Test Video",
            })
            job_id = (start.get_json(silent=True) or {}).get("job_id")
            self.assertTrue(job_id, "download must start")

            time.sleep(0.5)  # let a worker claim the job
            cancel = self.client.post("/cancel", json={"job_id": job_id})
            cancel_data = cancel.get_json(silent=True) or {}
            self.assertTrue(cancel_data.get("ok"), f"cancel failed: {cancel_data}")

            deadline = time.time() + 8.0
            state = None
            while time.time() < deadline:
                poll = self.client.get(f"/status/{job_id}")
                state = (poll.get_json(silent=True) or {}).get("state")
                if state == "cancelled":
                    break
                time.sleep(0.1)
            self.assertEqual(
                state, "cancelled",
                f"running job must end up cancelled; last state: {state}",
            )
        finally:
            _STUB_STATE["delay_seconds"] = 0.0

    def test_cancel_queued_job_and_unknown_job(self):
        server = self.server
        with server.JOBS_LOCK:
            job = server._create_job(
                "testcancel1", YT_URL, "best/best", "video", "360p", "t",
                VIDEO_ID,
            )
            server.JOBS["testcancel1"] = job  # intentionally NOT enqueued
        try:
            resp = self.client.post("/cancel", json={"job_id": "testcancel1"})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"cancel queued failed: {data}")
            self.assertEqual(data.get("state"), "cancelled")
            with server.JOBS_LOCK:
                self.assertEqual(server.JOBS["testcancel1"]["state"], "cancelled")

            unknown = self.client.post("/cancel", json={"job_id": "missing"})
            self.assertEqual(unknown.status_code, 404)
        finally:
            with server.JOBS_LOCK:
                server.JOBS.pop("testcancel1", None)

    def test_jobs_listing_endpoint(self):
        resp = self.client.get("/jobs")
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/jobs failed: {data}")
        self.assertIn("jobs", data)
        self.assertIsInstance(data["jobs"], list)

    def test_audio_request_parsing(self):
        parse = self.server._parse_audio_request
        self.assertEqual(parse("MP3 320kbps"), ("mp3", "320"))
        self.assertEqual(parse("MP3 192kbps"), ("mp3", "192"))
        self.assertEqual(parse("MP3 128kbps"), ("mp3", "128"))
        self.assertEqual(parse("WAV (lossless)"), ("wav", None))
        self.assertEqual(parse("Opus"), ("opus", None))
        self.assertEqual(parse("M4A (AAC)"), ("m4a", None))
        self.assertEqual(parse("Original audio (m4a)"), (None, None))
        self.assertEqual(parse(""), (None, None))

    def test_selector_sanitize_without_ffmpeg(self):
        sanitize = self.server._sanitize_selector
        merged = "bestvideo[height<=1080]+bestaudio/best[height<=1080]"
        self.assertEqual(sanitize(merged, "video", False),
                         "best[height<=1080]/best",
                         "merged selector must become progressive without ffmpeg")
        self.assertEqual(sanitize(merged, "video", True), merged,
                         "with ffmpeg the selector passes through unchanged")
        self.assertEqual(sanitize("bestaudio", "audio", False), "bestaudio")

    def test_history_items_carry_retry_fields(self):
        # Run one download to completion, then check its history entry.
        payload = {
            "url": YT_URL,
            "selector": "best[height<=1080]/best",
            "mode": "video",
            "quality": "1080p",
            "title": "Test Video",
        }
        start = self.client.post("/download", json=payload)
        job_id = (start.get_json(silent=True) or {}).get("job_id")
        deadline = time.time() + 5.0
        while time.time() < deadline:
            poll = self.client.get(f"/status/{job_id}")
            if (poll.get_json(silent=True) or {}).get("state") == "finished":
                break
            time.sleep(0.1)
        resp = self.client.get("/history")
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/history failed: {data}")
        mine = [i for i in data.get("items", []) if i.get("job_id") == job_id]
        self.assertTrue(mine, "finished job must appear in history")
        item = mine[0]
        for key in ("url", "selector", "quality", "mode"):
            self.assertIn(key, item, f"history item missing {key}: {item}")

    def test_availability_error_classification(self):
        """Availability errors retry; network errors must not."""
        utils_mod = sys.modules["yt_dlp.utils"]
        unavailable = utils_mod.DownloadError(
            "ERROR: [youtube] abc: This video is not available")
        network = utils_mod.DownloadError(
            "URLError: <urlopen error [Errno -3] Temporary failure in name resolution>")
        self.assertTrue(self.server._is_availability_error(unavailable))
        self.assertFalse(self.server._is_availability_error(network))

    def test_final_error_message_gives_actionable_guidance(self):
        """When all clients failed, the error must explain the next steps."""
        utils_mod = sys.modules["yt_dlp.utils"]
        unavailable = utils_mod.DownloadError(
            "ERROR: [youtube] abc: This video is not available")
        message = self.server._final_error_message(unavailable)
        self.assertIn("player client", message)
        self.assertIn("cookies.txt", message)
        self.assertIn("yt-dlp", message)

    # -- 4. download + status polling ----------------------------------------

    def test_download_then_status_reaches_finished(self):
        # Ask the server which selector it recommends for the top quality.
        fmts_resp = self.client.post("/formats", json={"url": YT_URL})
        fmts = fmts_resp.get_json(silent=True) or {}
        top = (fmts.get("formats") or [{}])[0]

        payload = {
            "url": YT_URL,
            "selector": top.get("selector") or "best[height<=1080]/best",
            "mode": "video",
            "quality": top.get("quality") or "1080p",
            "title": "Test Video",
        }
        resp = self.client.post("/download", json=payload)
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "/download must return JSON")
        self.assertTrue(data.get("ok"), f"download start failed: {data}")
        job_id = data.get("job_id")
        self.assertTrue(job_id, "server must return a job_id")

        # Poll the job up to ~3 seconds until it reaches a terminal state.
        deadline = time.time() + 3.0
        status = {}
        while time.time() < deadline:
            poll = self.client.get(f"/status/{job_id}")
            status = poll.get_json(silent=True) or {}
            if status.get("state") in ("finished", "error"):
                break
            time.sleep(0.1)

        self.assertEqual(
            status.get("state"),
            "finished",
            f"video job did not finish in time; last status: {status}",
        )
        filename = status.get("filename") or ""
        self.assertTrue(filename, "finished job must have a filename set")
        self.assertTrue(
            "Test Video" in filename or "abc123" in filename
            or filename.endswith(".mp4"),
            f"unexpected filename: {filename!r}",
        )

    # -- 5. unknown job ------------------------------------------------------

    def test_status_unknown_job_returns_404(self):
        resp = self.client.get("/status/nonexistent")
        self.assertEqual(resp.status_code, 404, "unknown job must be a 404")
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "404 response must still be JSON")
        self.assertFalse(data.get("ok"), "404 payload must have ok=false")

    # -- 6. history -----------------------------------------------------------

    def test_history_returns_items_list(self):
        resp = self.client.get("/history")
        data = resp.get_json(silent=True)
        self.assertIsNotNone(data, "/history must return JSON")
        self.assertTrue(data.get("ok"), f"/history failed: {data}")
        self.assertIn("items", data, "/history must include an items list")
        self.assertIsInstance(data["items"], list)

    # -- 6b. v2.1: download-folder settings -----------------------------------

    def test_settings_endpoints_round_trip(self):
        """GET /settings, set a custom folder, reject bad paths, reset."""
        server = self.server
        original_dir = server.DOWNLOADS_DIR
        settings_file_existed = server.SETTINGS_PATH.exists()
        custom_dir = tempfile.mkdtemp(prefix="yqd-test-folder-")
        try:
            resp = self.client.get("/settings")
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"GET /settings failed: {data}")
            self.assertIn("download_dir", data)
            self.assertIn("download_dir_custom", data)

            # Set the custom folder (absolute temp dir).
            resp = self.client.post("/settings", json={"download_dir": custom_dir})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"POST /settings failed: {data}")
            self.assertTrue(data.get("download_dir_custom"))
            self.assertEqual(pathlib.Path(data["download_dir"]),
                             pathlib.Path(custom_dir))
            self.assertEqual(server.DOWNLOADS_DIR, pathlib.Path(custom_dir))
            # The choice must be persisted to settings.json.
            self.assertTrue(server.SETTINGS_PATH.exists())
            saved = json.loads(server.SETTINGS_PATH.read_text(encoding="utf-8"))
            self.assertEqual(saved.get("download_dir"), custom_dir)

            # A path under an existing FILE cannot become a directory.
            blocker = pathlib.Path(custom_dir) / "file.txt"
            blocker.write_text("x", encoding="utf-8")
            resp = self.client.post(
                "/settings", json={"download_dir": str(blocker / "nested")})
            data = resp.get_json(silent=True) or {}
            self.assertFalse(data.get("ok"), "impossible folder must be rejected")
            self.assertIn("download folder", (data.get("error") or ""))

            # An empty string resets to the automatic default.
            resp = self.client.post("/settings", json={"download_dir": ""})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"reset failed: {data}")
            self.assertFalse(data.get("download_dir_custom"))
            self.assertEqual(server.DOWNLOADS_DIR, original_dir)
        finally:
            with server._SETTINGS_LOCK:
                server._SETTINGS["download_dir"] = None
                server.DOWNLOADS_DIR = original_dir
            if not settings_file_existed and server.SETTINGS_PATH.exists():
                try:
                    server.SETTINGS_PATH.unlink()
                except OSError:
                    pass

    # -- 6c. v2.2: FFmpeg auto-provision + saved file path ---------------------

    def test_ffmpeg_autofetch_disabled_in_offline_tests(self):
        """YQD_AUTO_FFMPEG=0 opts out: state must settle on 'disabled'."""
        deadline = time.time() + 2.0
        while (time.time() < deadline
               and self.server.FFMPEG_STATE["status"] == "unknown"):
            time.sleep(0.05)
        self.assertEqual(self.server.FFMPEG_STATE["status"], "disabled")
        self.assertIsNone(self.server.FFMPEG_STATE["progress"])
        self.assertIsNone(self.server.FFMPEG_STATE["error"])

    def test_health_reports_ffmpeg_state_fields(self):
        """v2.2 /health carries ffmpeg_status/ffmpeg_progress for the UI."""
        resp = self.client.get("/health")
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/health failed: {data}")
        self.assertIn(
            data.get("ffmpeg_status"),
            {"unknown", "ready", "missing", "fetching", "failed", "disabled"},
            f"unexpected ffmpeg_status: {data}",
        )
        self.assertIsNone(data.get("ffmpeg_progress"))
        # Existing keys must all still be there.
        self.assertIn("ffmpeg", data)
        self.assertIn("downloads_dir", data)

    def test_settings_reports_ffmpeg_fields(self):
        """v2.2 GET /settings exposes the download dir + FFmpeg state."""
        resp = self.client.get("/settings")
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"GET /settings failed: {data}")
        self.assertIn("download_dir", data)
        self.assertIn("ffmpeg_status", data)
        self.assertIn("ffmpeg_progress", data)
        self.assertIsNone(data["ffmpeg_progress"])

    def test_settings_relative_path_resolves_under_server_dir(self):
        """A relative download_dir resolves against the server folder."""
        server = self.server
        original_dir = server.DOWNLOADS_DIR
        settings_file_existed = server.SETTINGS_PATH.exists()
        rel_name = "yqd-test-rel-downloads"
        expected = pathlib.Path(server.BASE_DIR) / rel_name
        try:
            resp = self.client.post("/settings", json={"download_dir": rel_name})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"POST /settings failed: {data}")
            self.assertEqual(pathlib.Path(data["download_dir"]), expected)
            self.assertEqual(server.DOWNLOADS_DIR, expected)
            self.assertTrue(expected.is_dir(), "relative folder must be created")
            # The choice must be persisted to settings.json.
            saved = json.loads(server.SETTINGS_PATH.read_text(encoding="utf-8"))
            self.assertEqual(saved.get("download_dir"), str(expected))

            # An empty string resets to the automatic default.
            resp = self.client.post("/settings", json={"download_dir": ""})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"reset failed: {data}")
            self.assertEqual(server.DOWNLOADS_DIR, original_dir)
        finally:
            with server._SETTINGS_LOCK:
                server._SETTINGS["download_dir"] = None
                server.DOWNLOADS_DIR = original_dir
            if not settings_file_existed and server.SETTINGS_PATH.exists():
                try:
                    server.SETTINGS_PATH.unlink()
                except OSError:
                    pass
            shutil.rmtree(expected, ignore_errors=True)

    def test_settings_rejects_impossible_download_dir(self):
        """An uncreatable folder fails with ok:false and a friendly error."""
        blocker_parent = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-block-"))
        blocker = blocker_parent / "file.txt"
        blocker.write_text("x", encoding="utf-8")
        candidates = [str(blocker / "nested")]  # parent is a FILE
        if os.name == "posix":
            # /proc does not allow creating directories (read-only pseudo fs).
            candidates.append("/proc/yqd-impossible/nested")
        try:
            for candidate in candidates:
                with self.subTest(path=candidate):
                    resp = self.client.post(
                        "/settings", json={"download_dir": candidate})
                    data = resp.get_json(silent=True) or {}
                    self.assertFalse(
                        data.get("ok"),
                        f"impossible folder must be rejected: {data}")
                    self.assertIn(
                        "download folder", (data.get("error") or ""),
                        f"error must be friendly: {data}")
        finally:
            shutil.rmtree(blocker_parent, ignore_errors=True)

    def test_public_job_exposes_filepath_and_download_dir(self):
        """v2.2: a finished job reports WHERE the file was saved."""
        server = self.server
        payload = {
            "url": YT_URL,
            "selector": "best[height<=1080]/best",
            "mode": "video",
            "quality": "1080p",
            "title": "Test Video",
        }
        start = self.client.post("/download", json=payload)
        job_id = (start.get_json(silent=True) or {}).get("job_id")
        self.assertTrue(job_id, "download must start")
        deadline = time.time() + 5.0
        while time.time() < deadline:
            poll = self.client.get(f"/status/{job_id}")
            if (poll.get_json(silent=True) or {}).get("state") == "finished":
                break
            time.sleep(0.1)
        with server.JOBS_LOCK:
            job = server.JOBS.get(job_id)
            snapshot = server._public_job(job) if job else {}
        self.assertEqual(snapshot.get("state"), "finished",
                         f"job must finish; snapshot: {snapshot}")
        self.assertTrue(snapshot.get("filepath"),
                        f"filepath must be a non-empty path: {snapshot}")
        self.assertEqual(snapshot.get("download_dir"), str(server.DOWNLOADS_DIR))
        # /status returns the same projection for the extension.
        status_data = self.client.get(f"/status/{job_id}").get_json(silent=True) or {}
        self.assertTrue(status_data.get("filepath"))
        self.assertIn("download_dir", status_data)

    def test_needs_ffmpeg_flag_marks_high_qualities(self):
        """v2.2: 2160p/1080p warn about merging only when FFmpeg is missing."""
        info = {
            "id": VIDEO_ID,
            "title": "Test Video",
            "duration": 100,
            "formats": [
                {"format_id": "v2160", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 2160, "tbr": 16000,
                 "url": "https://offline.stub/v2160"},
                {"format_id": "v1080", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 1080, "tbr": 4000,
                 "url": "https://offline.stub/v1080"},
                {"format_id": "v720", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 720, "tbr": 2000,
                 "url": "https://offline.stub/v720"},
                {"format_id": "v360", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 360, "tbr": 600,
                 "url": "https://offline.stub/v360"},
                {"format_id": "a1", "ext": "m4a", "vcodec": "none",
                 "acodec": "mp4a", "tbr": 128,
                 "url": "https://offline.stub/a1"},
            ],
        }
        formats, _audio = self.server._build_formats(info, False)
        by_height = {f["height"]: f for f in formats}
        self.assertEqual(sorted(by_height), [360, 720, 1080, 2160])
        self.assertTrue(by_height[2160].get("needs_ffmpeg"),
                        "2160p must flag needs_ffmpeg without ffmpeg")
        self.assertTrue(by_height[1080].get("needs_ffmpeg"),
                        "1080p must flag needs_ffmpeg without ffmpeg")
        self.assertNotIn("needs_ffmpeg", by_height[720],
                         "720p must not carry the needs_ffmpeg key")
        self.assertNotIn("needs_ffmpeg", by_height[360],
                         "360p must not carry the needs_ffmpeg key")
        # With FFmpeg available the key disappears everywhere.
        formats_ok, _audio_ok = self.server._build_formats(info, True)
        self.assertTrue(
            all("needs_ffmpeg" not in f for f in formats_ok),
            f"needs_ffmpeg must be absent with ffmpeg: {formats_ok}")

    def test_formats_payload_includes_dir_and_ffmpeg_progress(self):
        """v2.2 /formats exposes the save location + auto-install state."""
        server = self.server
        server._info_cache_clear()
        try:
            resp = self.client.post("/formats", json={"url": YT_URL})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"/formats failed: {data}")
            self.assertEqual(data.get("download_dir"), str(server.DOWNLOADS_DIR))
            self.assertFalse(data.get("ffmpeg_fetching"),
                             "offline tests must never see a fetch in flight")
            self.assertIsNone(data.get("ffmpeg_progress"))
        finally:
            server._info_cache_clear()

    def test_ffmpeg_location_opt_prefers_bundled_binary(self):
        """_ffmpeg_location_opt: {} on PATH, bundled dir when shadowed."""
        server = self.server
        # Normal machine (ffmpeg on PATH in CI, no bundled copy): no override.
        self.assertEqual(server._ffmpeg_location_opt(), {})

        # Fake bundled binary in server/bin; PATH ffmpeg is shadowed off via
        # a module-attribute monkeypatch (restored right after).
        fake = pathlib.Path(server._BUNDLED_FFMPEG)
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("not a real binary", encoding="utf-8")
        real_shutil = server.shutil
        server.shutil = types.SimpleNamespace(which=lambda name: None)
        try:
            opt = server._ffmpeg_location_opt()
        finally:
            server.shutil = real_shutil
            try:
                fake.unlink()
                fake.parent.rmdir()
            except OSError:
                pass
        self.assertEqual(
            opt, {"ffmpeg_location": str(server.FFMPEG_BIN_DIR)},
            f"bundled ffmpeg must be surfaced: {opt}")

    def test_history_item_includes_filepath(self):
        """v2.2: history entries carry the full saved path."""
        payload = {
            "url": YT_URL,
            "selector": "best[height<=1080]/best",
            "mode": "video",
            "quality": "1080p",
            "title": "Test Video",
        }
        start = self.client.post("/download", json=payload)
        job_id = (start.get_json(silent=True) or {}).get("job_id")
        self.assertTrue(job_id, "download must start")
        deadline = time.time() + 5.0
        while time.time() < deadline:
            poll = self.client.get(f"/status/{job_id}")
            if (poll.get_json(silent=True) or {}).get("state") == "finished":
                break
            time.sleep(0.1)
        resp = self.client.get("/history")
        data = resp.get_json(silent=True) or {}
        self.assertTrue(data.get("ok"), f"/history failed: {data}")
        mine = [i for i in data.get("items", []) if i.get("job_id") == job_id]
        self.assertTrue(mine, "finished job must appear in history")
        self.assertTrue(mine[0].get("filepath"),
                        f"history item must include filepath: {mine[0]}")

    # -- 7. CORS preflight -----------------------------------------------------

    def test_options_health_returns_204_with_cors_headers(self):
        resp = self.client.options("/health")
        self.assertEqual(resp.status_code, 204, "OPTIONS preflight must be 204")
        self.assertIn("Access-Control-Allow-Origin", resp.headers)
        self.assertIn("Access-Control-Allow-Headers", resp.headers)
        self.assertIn("Access-Control-Allow-Methods", resp.headers)


# =============================================================================
# v2.3 section - subtitle sidecars, cancel cleanup, /jobs/clear, 4K audit
# =============================================================================

class _RecordingYoutubeDL(_StubYoutubeDL):
    """_StubYoutubeDL that records every instantiation.

    v2.3 runs up to two YoutubeDL passes per video job (the main download
    plus the subtitle sidecar fetch); tests assert on the opts each pass
    received via _RecordingYoutubeDL.instances.
    """

    instances = []

    def __init__(self, opts=None):
        super().__init__(opts)
        _RecordingYoutubeDL.instances.append(self)


class ServerV23Tests(unittest.TestCase):
    """v2.3 features (fully offline): automatic captions + subtitle sidecar
    guarantee, leftover-file cleanup after cancel/failure, POST /jobs/clear,
    the subtitle_file payload field and the 2160p selector regression."""

    @classmethod
    def setUpClass(cls):
        if SERVER_MODULE is None:
            raise unittest.SkipTest(
                "server.py is not importable yet: "
                f"{SERVER_IMPORT_ERROR}"
            )
        app = _find_flask_app(SERVER_MODULE)
        if app is None:
            raise unittest.SkipTest("server.py does not expose a Flask app")
        app.config["TESTING"] = True
        cls.server = SERVER_MODULE
        cls.client = app.test_client()

    # -- v2.3 a. subtitle opts (writesubtitles + writeautomaticsub) ----------

    def test_v23_video_subtitle_opts_request_automatic_subtitles(self):
        """The main pass must request auto-generated captions and a second
        skip_download pass must guarantee the sidecar next to the video.

        Regression for the user-confirmed bug: videos with ONLY auto-generated
        captions ended up without playable subtitles in VLC because the opts
        never set writeautomaticsub, so yt-dlp silently downloaded nothing.
        """
        server = self.server
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-v23-subs-"))
        real_dir = server.DOWNLOADS_DIR
        real_ffmpeg = server.ffmpeg_available
        real_ydl = server.yt_dlp.YoutubeDL
        server.DOWNLOADS_DIR = tmp
        server.ffmpeg_available = lambda: False  # deterministic: no embedding
        server.yt_dlp.YoutubeDL = _RecordingYoutubeDL
        _RecordingYoutubeDL.instances = []
        try:
            with server.JOBS_LOCK:
                server.JOBS["v23sub1"] = server._create_job(
                    "v23sub1", YT_URL, "best[height<=1080]/best", "video",
                    "1080p", "Test Video", VIDEO_ID, subtitle="en",
                )
            server._run_job("v23sub1")

            # v2.5: the sidecar pass now runs in a background daemon thread
            # (the worker slot is freed immediately - queue-speed fix), so
            # wait briefly for it; the stub YoutubeDL is instant, so this
            # poll is deterministic and only ever waits for the thread.
            deadline = time.time() + 5.0
            passes = []
            while True:
                passes = list(_RecordingYoutubeDL.instances)
                if len(passes) >= 2:
                    with server.JOBS_LOCK:
                        job_now = server.JOBS.get("v23sub1") or {}
                    if job_now.get("subtitle_file"):
                        break
                if time.time() >= deadline:
                    break
                time.sleep(0.02)
            self.assertGreaterEqual(
                len(passes), 2,
                f"main download + sidecar pass must run, got {len(passes)}")

            main_opts = passes[0].opts
            self.assertTrue(main_opts.get("writesubtitles"))
            self.assertTrue(
                main_opts.get("writeautomaticsub"),
                "auto-generated caption tracks must be requested")
            self.assertEqual(main_opts.get("subtitleslangs"), ["en"])
            self.assertEqual(main_opts.get("subtitlesformat"), "srt/vtt/best")

            side_opts = passes[1].opts
            self.assertTrue(side_opts.get("skip_download"))
            self.assertTrue(side_opts.get("writesubtitles"))
            self.assertTrue(side_opts.get("writeautomaticsub"))
            self.assertEqual(side_opts.get("subtitleslangs"), ["en"])
            self.assertEqual(
                side_opts.get("outtmpl"), main_opts.get("outtmpl"),
                "the sidecar pass must use the same outtmpl")

            with server.JOBS_LOCK:
                job = server.JOBS.get("v23sub1") or {}
            self.assertEqual(job.get("state"), "finished",
                             f"job must finish; job: {job}")
            self.assertTrue(
                (job.get("subtitle_file") or "").endswith(".en.srt"),
                f"sidecar path must be stored on the job: {job}")

            status = self.client.get(
                "/status/v23sub1").get_json(silent=True) or {}
            self.assertTrue(status.get("subtitle_file"),
                            f"/status must carry the sidecar path: {status}")

            hist = self.client.get("/history").get_json(silent=True) or {}
            mine = [i for i in hist.get("items", [])
                    if i.get("job_id") == "v23sub1"]
            self.assertTrue(mine, "finished job must appear in history")
            self.assertIn("subtitle_file", mine[0],
                          f"history item missing subtitle_file: {mine[0]}")
        finally:
            server.yt_dlp.YoutubeDL = real_ydl
            server.ffmpeg_available = real_ffmpeg
            server.DOWNLOADS_DIR = real_dir
            with server.JOBS_LOCK:
                server.JOBS.pop("v23sub1", None)
            shutil.rmtree(tmp, ignore_errors=True)

    # -- v2.3 b. leftover-file cleanup after cancel/failure ------------------

    def test_v23_cleanup_job_files_deletes_leftovers_keeps_old_output(self):
        """.part/.fNNN/zero-byte/fresh files die; old completed output stays."""
        server = self.server
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-v23-clean-"))
        real_dir = server.DOWNLOADS_DIR
        server.DOWNLOADS_DIR = tmp
        base = f"Test Video [{VIDEO_ID}]"
        now = time.time()
        year_ago = now - 365 * 24 * 3600
        try:
            with server.JOBS_LOCK:
                job = server._create_job(
                    "v23clean1", YT_URL, "best[height<=1080]/best", "video",
                    "1080p", "Test Video", VIDEO_ID,
                )
                job["state"] = "cancelled"
                job["started_at"] = now
                job["_filename_hint"] = str(tmp / f"{base}.mp4")
                server.JOBS["v23clean1"] = job

            # Partial download, merge fragment (even with an OLD mtime:
            # partials and fragments die regardless of their age)...
            part = tmp / f"{base}.mp4.part"
            part.write_text("partial", encoding="utf-8")
            frag = tmp / f"{base}.f137.mp4"
            frag.write_text("fragment", encoding="utf-8")
            os.utime(frag, (year_ago, year_ago))
            # ...a zero-byte output (dies regardless of mtime)...
            zero = tmp / f"{base}.mp4"
            zero.touch()
            os.utime(zero, (year_ago, year_ago))
            # ...a fresh (post-start) sidecar...
            fresh_sidecar = tmp / f"{base}.en.srt"
            fresh_sidecar.write_text("WEBVTT", encoding="utf-8")
            # ...and an old completed sidecar that must survive.
            old_sidecar = tmp / f"{base}.hi.srt"
            old_sidecar.write_text("WEBVTT", encoding="utf-8")
            os.utime(old_sidecar, (year_ago, year_ago))

            server._cleanup_job_files("v23clean1")

            self.assertFalse(part.exists(), ".part file must be deleted")
            self.assertFalse(frag.exists(),
                             ".fNNN fragment must die even with an old mtime")
            self.assertFalse(zero.exists(),
                             "zero-byte output must die even with an old mtime")
            self.assertFalse(fresh_sidecar.exists(),
                             "file written after start must be deleted")
            self.assertTrue(old_sidecar.exists(),
                            "old completed sidecar must survive (mtime guard)")

            # The COMPLETED output of an earlier successful download of the
            # same video (old mtime, non-empty) must survive the cleanup.
            old_video = tmp / f"{base}.mp4"
            old_video.write_text("completed long ago", encoding="utf-8")
            os.utime(old_video, (year_ago, year_ago))
            leftover = tmp / f"{base}.mp4.ytdl"
            leftover.write_text("x", encoding="utf-8")
            server._cleanup_job_files("v23clean1")
            self.assertTrue(
                old_video.exists(),
                "old completed mp4 must survive cancellation cleanup")
            self.assertFalse(leftover.exists())

            # A fresh (mtime >= started_at) mp4 IS the corrupt half-merged
            # output of THIS job - it must go even though it is media.
            with server.JOBS_LOCK:
                job2 = server._create_job(
                    "v23clean2", YT_URL, "best[height<=1080]/best", "video",
                    "1080p", "Other Video", "xyz789abcde",
                )
                job2["state"] = "error"
                job2["started_at"] = now
                server.JOBS["v23clean2"] = job2
            fresh_mp4 = tmp / "Other Video [xyz789abcde].mp4"
            fresh_mp4.write_text("half merged", encoding="utf-8")
            server._cleanup_job_files("v23clean2")
            self.assertFalse(fresh_mp4.exists(),
                             "fresh half-merged mp4 must be deleted")

            # Guard: jobs in state 'finished' are never cleaned up.
            with server.JOBS_LOCK:
                server.JOBS["v23clean1"]["state"] = "finished"
            junk = tmp / f"{base}.mp4.part"
            junk.write_text("x", encoding="utf-8")
            server._cleanup_job_files("v23clean1")
            self.assertTrue(junk.exists(), "finished jobs must not be cleaned")
        finally:
            server.DOWNLOADS_DIR = real_dir
            with server.JOBS_LOCK:
                server.JOBS.pop("v23clean1", None)
                server.JOBS.pop("v23clean2", None)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_v23_cleanup_fallback_sweeps_fresh_partials_without_hint(self):
        """Cancel before the first progress tick: no video id, no hint.

        v2.3 regression (live test caught it): the hook raised on the very
        first tick after the cancel request, so _filename_hint was never
        stored. The fallback sweep must still delete fresh partial/fragment
        files, must protect files another ACTIVE job is writing, and must
        never touch completed media files.
        """
        server = self.server
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-v23-sweep-"))
        real_dir = server.DOWNLOADS_DIR
        server.DOWNLOADS_DIR = tmp
        now = time.time()
        year_ago = now - 365 * 24 * 3600
        try:
            with server.JOBS_LOCK:
                job = server._create_job(
                    "v23sweep1", YT_URL, "best/best", "video", "360p", "t",
                    None)  # generic URL -> no video id at all
                job["state"] = "cancelled"
                job["started_at"] = now
                job["_filename_hint"] = None
                server.JOBS["v23sweep1"] = job
                # A second job still downloading: its partial files are
                # protected by its hint.
                other = server._create_job(
                    "v23sweep2", YT_URL, "best/best", "video", "360p", "t",
                    None)
                other["state"] = "downloading"
                other["_filename_hint"] = str(tmp / "Protected [abcdefghij].mp4")
                server.JOBS["v23sweep2"] = other

            orphan_part = tmp / "slow [slow].unknown_video.part"
            orphan_part.write_text("partial", encoding="utf-8")
            orphan_frag = tmp / "slow [slow].f137.mp4"
            orphan_frag.write_text("fragment", encoding="utf-8")
            protected_part = tmp / "Protected [abcdefghij].mp4.part"
            protected_part.write_text("busy", encoding="utf-8")
            completed = tmp / "Finished Long Ago.mp4"
            completed.write_text("done", encoding="utf-8")
            os.utime(completed, (year_ago, year_ago))
            old_part = tmp / "Old Crash [abc123def45].mp4.part"
            old_part.write_text("stale", encoding="utf-8")
            os.utime(old_part, (year_ago, year_ago))

            server._cleanup_job_files("v23sweep1")

            self.assertFalse(orphan_part.exists(),
                             "fresh orphan .part must be swept")
            self.assertFalse(orphan_frag.exists(),
                             "fresh orphan fragment must be swept")
            self.assertTrue(protected_part.exists(),
                            "another active job's .part must be protected")
            self.assertTrue(completed.exists(),
                            "completed media must never be swept")
            self.assertTrue(old_part.exists(),
                            "stale .part older than started_at must survive "
                            "the fallback (no ownership evidence)")
        finally:
            server.DOWNLOADS_DIR = real_dir
            with server.JOBS_LOCK:
                server.JOBS.pop("v23sweep1", None)
                server.JOBS.pop("v23sweep2", None)
            shutil.rmtree(tmp, ignore_errors=True)

    # -- v2.3 c. POST /jobs/clear ---------------------------------------------

    def test_v23_jobs_clear_drops_terminal_keeps_active(self):
        """POST /jobs/clear removes finished/error/cancelled jobs only."""
        server = self.server
        with server.JOBS_LOCK:
            # Start from a clean registry so the cleared count is exact
            # (earlier tests may have left terminal jobs behind).
            for jid in [j for j, jb in server.JOBS.items()
                        if jb.get("state") not in
                        ("queued", "downloading", "processing")]:
                server.JOBS.pop(jid, None)
            active = server._create_job(
                "v23active", YT_URL, "best/best", "video", "360p", "t",
                VIDEO_ID)
            active["state"] = "downloading"
            cancelled = server._create_job(
                "v23gone1", YT_URL, "best/best", "video", "360p", "t",
                VIDEO_ID)
            cancelled["state"] = "cancelled"
            cancelled["finished_at"] = time.time()
            finished = server._create_job(
                "v23gone2", YT_URL, "best/best", "video", "360p", "t",
                VIDEO_ID)
            finished["state"] = "finished"
            finished["finished_at"] = time.time()
            server.JOBS["v23active"] = active
            server.JOBS["v23gone1"] = cancelled
            server.JOBS["v23gone2"] = finished
        try:
            resp = self.client.post("/jobs/clear")
            self.assertEqual(resp.status_code, 200,
                             "/jobs/clear must answer HTTP 200")
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"/jobs/clear failed: {data}")
            self.assertEqual(data.get("cleared"), 2,
                             f"unexpected /jobs/clear payload: {data}")
            with server.JOBS_LOCK:
                self.assertIn("v23active", server.JOBS,
                              "active jobs must never be cleared")
                self.assertEqual(server.JOBS["v23active"]["state"],
                                 "downloading")
                self.assertNotIn("v23gone1", server.JOBS)
                self.assertNotIn("v23gone2", server.JOBS)
        finally:
            with server.JOBS_LOCK:
                server.JOBS.pop("v23active", None)

    # -- v2.3 d. subtitle_file in /status and /jobs payloads ------------------

    def test_v23_status_and_jobs_payloads_carry_subtitle_file(self):
        """subtitle_file must be present (None without a subtitle) in both
        the /status and the /jobs payloads."""
        server = self.server
        with server.JOBS_LOCK:
            server.JOBS["v23payload"] = server._create_job(
                "v23payload", YT_URL, "best[height<=1080]/best", "video",
                "1080p", "Test Video", VIDEO_ID,
            )  # no subtitle requested
        try:
            status = self.client.get(
                "/status/v23payload").get_json(silent=True) or {}
            self.assertTrue(status.get("ok"))
            self.assertIn("subtitle_file", status,
                          f"/status payload missing subtitle_file: {status}")
            self.assertIsNone(status["subtitle_file"])

            jobs = self.client.get("/jobs").get_json(silent=True) or {}
            mine = [j for j in jobs.get("jobs", [])
                    if j.get("job_id") == "v23payload"]
            self.assertTrue(mine, "seeded job must appear in /jobs")
            self.assertIn("subtitle_file", mine[0],
                          f"/jobs payload missing subtitle_file: {mine[0]}")
            self.assertIsNone(mine[0]["subtitle_file"])
        finally:
            with server.JOBS_LOCK:
                server.JOBS.pop("v23payload", None)

    # -- v2.3 e. 4K audit: 2160p selector regression ---------------------------

    def test_v23_2160p_selector_with_ffmpeg_regression(self):
        """2160p must exist WITH ffmpeg and keep its merged selector.

        Regression guard for the v2.3 4K audit: _build_formats(info, True)
        emits exactly one 2160p entry with selector
        'bestvideo[height<=2160]+bestaudio/best[height<=2160]' and NO
        needs_ffmpeg flag; _sanitize_selector must not degrade the merged
        selector when ffmpeg IS available (only without it).
        """
        info = {
            "id": VIDEO_ID,
            "title": "Test Video",
            "duration": 100,
            "formats": [
                {"format_id": "v2160", "ext": "webm", "vcodec": "vp9",
                 "acodec": "none", "height": 2160, "fps": 30, "tbr": 16000,
                 "filesize": 100_000_000,
                 "url": "https://offline.stub/v2160"},
                {"format_id": "v1080", "ext": "mp4", "vcodec": "avc1",
                 "acodec": "none", "height": 1080, "tbr": 4000,
                 "filesize": 10_000_000,
                 "url": "https://offline.stub/v1080"},
                {"format_id": "a1", "ext": "m4a", "vcodec": "none",
                 "acodec": "mp4a", "tbr": 128, "filesize": 1_000_000,
                 "url": "https://offline.stub/a1"},
            ],
        }
        formats, audio = self.server._build_formats(info, True)
        four_k = [f for f in formats if f.get("height") == 2160]
        self.assertEqual(len(four_k), 1,
                         f"exactly one 2160p entry expected: {formats}")
        entry = four_k[0]
        self.assertEqual(entry.get("quality"), "2160p")
        self.assertEqual(
            entry.get("selector"),
            "bestvideo[height<=2160]+bestaudio/best[height<=2160]",
            f"4K must keep the merged selector: {entry}")
        self.assertNotIn(
            "needs_ffmpeg", entry,
            "needs_ffmpeg must never appear when ffmpeg is available")
        self.assertTrue(audio, "audio entries must still be present")
        self.assertEqual(
            self.server._sanitize_selector(entry["selector"], "video", True),
            entry["selector"],
            "with ffmpeg the merged 4K selector must pass through unchanged")
        self.assertEqual(
            self.server._sanitize_selector(entry["selector"], "video", False),
            "best[height<=2160]/best",
            "without ffmpeg the merged 4K selector must degrade")

    def test_v23_2160p_run_job_merges_to_mp4_with_ffmpeg(self):
        """_run_job must apply merge_output_format='mp4' for the 4K merged
        selector when ffmpeg is available (2160p actually downloads as one
        playable file)."""
        server = self.server
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-v23-4k-"))
        real_dir = server.DOWNLOADS_DIR
        real_ffmpeg = server.ffmpeg_available
        real_ydl = server.yt_dlp.YoutubeDL
        server.DOWNLOADS_DIR = tmp
        server.ffmpeg_available = lambda: True
        server.yt_dlp.YoutubeDL = _RecordingYoutubeDL
        _RecordingYoutubeDL.instances = []
        try:
            with server.JOBS_LOCK:
                server.JOBS["v23fourk"] = server._create_job(
                    "v23fourk", YT_URL,
                    "bestvideo[height<=2160]+bestaudio/best[height<=2160]",
                    "video", "2160p", "Test Video", VIDEO_ID,
                )
            server._run_job("v23fourk")
            passes = list(_RecordingYoutubeDL.instances)
            self.assertGreaterEqual(len(passes), 1, "main download must run")
            main_opts = passes[0].opts
            self.assertEqual(
                main_opts.get("merge_output_format"), "mp4",
                f"4K job must merge to mp4 when ffmpeg exists: {main_opts}")
            self.assertEqual(
                main_opts.get("format"),
                "bestvideo[height<=2160]+bestaudio/best[height<=2160]")
            with server.JOBS_LOCK:
                job = server.JOBS.get("v23fourk") or {}
            self.assertEqual(job.get("state"), "finished",
                             f"4K job must finish; job: {job}")
        finally:
            server.yt_dlp.YoutubeDL = real_ydl
            server.ffmpeg_available = real_ffmpeg
            server.DOWNLOADS_DIR = real_dir
            with server.JOBS_LOCK:
                server.JOBS.pop("v23fourk", None)
            shutil.rmtree(tmp, ignore_errors=True)


# =============================================================================
# v2.4 section - single-instance guard + companion watchdog
# =============================================================================

# Kept local to this section so the rest of the file's import block stays
# untouched (all v2.4 tests are offline: urlopen is always stubbed).
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

WATCHDOG_PATH = PROJECT_ROOT / "server" / "companion_watchdog.py"


def _load_watchdog_module():
    """Import server/companion_watchdog.py by file path (mirrors server.py).

    The server/ directory has no __init__.py, so - just like server.py -
    the watchdog is loaded via importlib from its file path.
    """
    if not WATCHDOG_PATH.exists():
        return None, f"companion_watchdog.py not found at {WATCHDOG_PATH}"
    spec = importlib.util.spec_from_file_location(
        "companion_watchdog", WATCHDOG_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["companion_watchdog"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - surface any import failure
        sys.modules.pop("companion_watchdog", None)
        return None, f"importing companion_watchdog.py failed: {exc!r}"
    return module, None


WATCHDOG_MODULE, WATCHDOG_IMPORT_ERROR = _load_watchdog_module()


class _FakeUrllibResponse:
    """Minimal urlopen() stand-in: read() + context-manager protocol."""

    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class ServerV24Tests(unittest.TestCase):
    """v2.4 features (fully offline): single-instance guard + watchdog.

    Every test stubs urllib.request.urlopen, so nothing here ever opens a
    real socket or touches a real server on port 8765.
    """

    @classmethod
    def setUpClass(cls):
        if SERVER_MODULE is None:
            raise unittest.SkipTest(
                "server.py is not importable yet (parallel build): "
                f"{SERVER_IMPORT_ERROR}"
            )
        if WATCHDOG_MODULE is None:
            raise unittest.SkipTest(
                "companion_watchdog.py is not importable: "
                f"{WATCHDOG_IMPORT_ERROR}"
            )
        cls.server = SERVER_MODULE
        cls.watchdog = WATCHDOG_MODULE

    # -- v2.4 a. single-instance guard (server.py) ----------------------------

    def test_v24_server_already_running_false_when_nothing_listening(self):
        """urlopen raising URLError (nothing on 8765) -> helper is False."""
        server = self.server
        real_urlopen = urllib.request.urlopen

        def _refused(*args, **kwargs):
            raise urllib.error.URLError("Connection refused")

        urllib.request.urlopen = _refused
        try:
            self.assertFalse(
                server._server_already_running(),
                "with nothing listening the guard must report 'not running'")
        finally:
            urllib.request.urlopen = real_urlopen

    def test_v24_server_already_running_true_on_ok_health(self):
        """A /health payload with ok==True -> another instance is running."""
        server = self.server
        real_urlopen = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: _FakeUrllibResponse(
            b'{"ok": true, "version": "2.4.0"}')
        try:
            self.assertTrue(
                server._server_already_running(),
                "a healthy answering instance must count as 'already running'")
        finally:
            urllib.request.urlopen = real_urlopen

    # -- v2.4 b. watchdog health parsing + identity guard ----------------------

    def test_v24_watchdog_health_parses_name_guard(self):
        """check_health(): ok-but-foreign payload -> False; ours -> True.

        The watchdog must not mistake an unrelated app squatting on port
        8765 for our server, so a payload with ok==True but no name/version
        identity is rejected; the full server payload is accepted.
        """
        wd = self.watchdog
        real_urlopen = urllib.request.urlopen
        cases = [
            # ok==True but no identity -> NOT our server.
            (b'{"ok": true}', False),
            # Full payload from our /health (name/version present) -> ours.
            (b'{"ok": true, "name": "YouTube Quality Downloader", '
             b'"version": "2.4.0"}', True),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                urllib.request.urlopen = (
                    lambda *a, **k: _FakeUrllibResponse(payload))
                try:
                    self.assertEqual(
                        wd.check_health(), expected,
                        f"check_health({payload!r}) must be {expected}")
                finally:
                    urllib.request.urlopen = real_urlopen

    def test_v24_watchdog_is_server_healthy_wrapper_matches_check(self):
        """is_server_healthy() is a thin wrapper around check_health()."""
        wd = self.watchdog
        real_urlopen = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: _FakeUrllibResponse(
            b'{"ok": true, "version": "2.4.0"}')
        try:
            self.assertTrue(wd.is_server_healthy(),
                            "healthy payload -> wrapper must be True")
        finally:
            urllib.request.urlopen = real_urlopen

        def _refused(*args, **kwargs):
            raise urllib.error.URLError("Connection refused")

        urllib.request.urlopen = _refused
        try:
            self.assertFalse(wd.is_server_healthy(),
                             "probe failure -> wrapper must be False")
        finally:
            urllib.request.urlopen = real_urlopen

    # -- v2.4 c. watchdog log cap ----------------------------------------------

    def test_v24_watchdog_log_caps_file(self):
        """A >200 KB watchdog.log is truncated to its tail on the next log()."""
        wd = self.watchdog
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="yqd-test-v24-log-"))
        fake_log = tmp / "watchdog.log"
        real_log_file = wd.LOG_FILE
        try:
            wd.LOG_FILE = fake_log
            # ~218 KB of filler lines: above the 200 KB cap on purpose.
            fake_log.write_text(("x" * 120 + "\n") * 1800, encoding="utf-8")
            wd.log("first v2.4 line after the cap")
            wd.log("second v2.4 line newest")
            size = fake_log.stat().st_size
            self.assertLess(size, 200 * 1024,
                            f"log must be capped below 200 KB, got {size}")
            content = fake_log.read_text(encoding="utf-8")
            self.assertIn("second v2.4 line newest", content,
                          "the newest line must survive the cap")
        finally:
            wd.LOG_FILE = real_log_file
            shutil.rmtree(tmp, ignore_errors=True)


# =============================================================================
# v2.5 section - named subtitle tracks, 6-slot pool, lang variants, batch cap
# =============================================================================

class _AutoCaptionYoutubeDL(_StubYoutubeDL):
    """_StubYoutubeDL whose info dict carries automatic_captions (v2.5).

    The /formats integration test swaps this in for yt_dlp.YoutubeDL (the
    same monkeypatch pattern the v2.3 tests use with _RecordingYoutubeDL)
    so the response contains an auto-caption track ('aa') whose entries
    have no 'name', proving the built-in fallback table resolves it end to
    end through the real endpoint.
    """

    INFO = dict(FAKE_INFO, automatic_captions={
        "aa": [{"ext": "vtt", "url": "https://offline.stub/aa.vtt"}],
    })

    def extract_info(self, url, download=True, **kwargs):
        if self.opts.get("extract_flat"):
            return dict(FAKE_PLAYLIST)
        return dict(self.INFO)


class TestV25Features(unittest.TestCase):
    """v2.5 features (fully offline): named subtitle tracks, the 6-slot
    download pool, subtitle language variants and the /formats name
    integration, plus a regression guard for the 50-URL batch cap.

    These tests encode the agreed v2.5 interface; the server implements it
    in parallel (helper _subtitle_lang_variants, MAX_CONCURRENT_DOWNLOADS
    raised 3 -> 6, _extract_subtitle_list items gaining a 'name' key).
    """

    @classmethod
    def setUpClass(cls):
        if SERVER_MODULE is None:
            raise unittest.SkipTest(
                "server.py is not importable yet (parallel build): "
                f"{SERVER_IMPORT_ERROR}"
            )
        app = _find_flask_app(SERVER_MODULE)
        if app is None:
            raise unittest.SkipTest("server.py does not expose a Flask app")
        app.config["TESTING"] = True
        cls.server = SERVER_MODULE
        cls.client = app.test_client()

    # -- v2.5 a. named subtitle tracks -----------------------------------------

    def test_v25_extract_subtitle_list_includes_track_names(self):
        """_extract_subtitle_list items are exactly {'lang', 'name', 'auto'}.

        Names come from the track entry itself when present ('English',
        'Abkhazian') and from the built-in fallback table otherwise
        ('hi' -> 'Hindi', 'aa' -> 'Afar'). Manual tracks come first
        (sorted), then auto-generated ones (sorted).
        """
        info = {
            "subtitles": {
                "en": [{"name": "English", "ext": "vtt"}],
                "hi": [{"ext": "vtt"}],
            },
            "automatic_captions": {
                "aa": [{"ext": "vtt"}],
                "ab": [{"name": "Abkhazian", "ext": "vtt"}],
            },
        }
        tracks = self.server._extract_subtitle_list(info)
        self.assertEqual(
            [t["lang"] for t in tracks],
            ["en", "hi", "aa", "ab"],
            f"manual tracks first (sorted), then auto (sorted): {tracks}",
        )
        by_lang = {t["lang"]: t for t in tracks}
        self.assertEqual(by_lang["en"].get("name"), "English",
                         f"'en' name must come from the entry: {by_lang['en']}")
        self.assertEqual(by_lang["hi"].get("name"), "Hindi",
                         f"'hi' name must come from the fallback table: "
                         f"{by_lang['hi']}")
        self.assertEqual(by_lang["aa"].get("name"), "Afar",
                         f"'aa' name must come from the fallback table: "
                         f"{by_lang['aa']}")
        self.assertEqual(by_lang["ab"].get("name"), "Abkhazian",
                         f"'ab' name must come from the entry: {by_lang['ab']}")
        self.assertFalse(by_lang["en"].get("auto"), "'en' must be manual")
        self.assertFalse(by_lang["hi"].get("auto"), "'hi' must be manual")
        self.assertTrue(by_lang["aa"].get("auto"), "'aa' must be auto")
        self.assertTrue(by_lang["ab"].get("auto"), "'ab' must be auto")
        for track in tracks:
            self.assertEqual(
                set(track.keys()), {"lang", "name", "auto"},
                f"item must be exactly {{'lang', 'name', 'auto'}}: {track}")
            self.assertIsInstance(
                track["name"], (str, type(None)),
                f"name must be a string or None, never missing: {track}")

    # -- v2.5 b. six-slot download pool -----------------------------------------

    def test_v25_max_concurrent_downloads_is_six(self):
        """v2.5 raises the worker pool from 3 to MAX_CONCURRENT_DOWNLOADS=6."""
        self.assertEqual(
            self.server.MAX_CONCURRENT_DOWNLOADS, 6,
            f"v2.5 pool size must be 6, got: "
            f"{self.server.MAX_CONCURRENT_DOWNLOADS}",
        )

    # -- v2.5 c. subtitle language variants --------------------------------------

    def test_v25_subtitle_lang_variants(self):
        """_subtitle_lang_variants expands a requested code to its fallbacks."""
        variants = self.server._subtitle_lang_variants
        self.assertEqual(
            variants("ar-orig"), ["ar-orig", "ar"],
            "regional '-orig' code must fall back to the base language")
        self.assertEqual(
            variants("en"), ["en"],
            "a plain code must not gain any fallback variant")
        self.assertEqual(
            variants("pt-BR"), ["pt-BR", "pt"],
            "region-tagged codes must fall back to the base language")

    # -- v2.5 d. /formats subtitle names (integration) ----------------------------

    def test_v25_formats_response_subtitle_names_integration(self):
        """POST /formats: every subtitle item carries a 'name'; 'aa' -> 'Afar'.

        Mirrors test_formats_response_includes_subtitles, but with a stub
        whose info dict carries automatic_captions so the auto-caption
        fallback table is exercised end to end through the real endpoint.
        """
        server = self.server
        server._info_cache_clear()
        real_ydl = server.yt_dlp.YoutubeDL
        server.yt_dlp.YoutubeDL = _AutoCaptionYoutubeDL
        try:
            resp = self.client.post("/formats", json={"url": YT_URL})
            data = resp.get_json(silent=True) or {}
            self.assertTrue(data.get("ok"), f"/formats failed: {data}")
            subs = data.get("subtitles")
            self.assertIsInstance(
                subs, list, "response must include a subtitles list")
            for item in subs:
                self.assertIn("name", item,
                              f"subtitle item missing 'name': {item}")
                self.assertIsInstance(
                    item["name"], (str, type(None)),
                    f"'name' must be a string or None: {item}")
            by_lang = {s.get("lang"): s for s in subs}
            aa = by_lang.get("aa")
            self.assertIsNotNone(
                aa, f"auto-caption track 'aa' missing from /formats: {subs}")
            self.assertEqual(
                aa.get("name"), "Afar",
                f"'aa' must resolve via the fallback table: {aa}")
            self.assertTrue(aa.get("auto"), f"'aa' must be flagged auto: {aa}")
        finally:
            server.yt_dlp.YoutubeDL = real_ydl
            server._info_cache_clear()
            server._CLIENT_HINTS.clear()

    # -- v2.5 e. regression guard: batch cap stays at 50 ---------------------------

    def test_v25_batch_url_cap_still_fifty(self):
        """Regression guard: MAX_BATCH_URLS is still 50 (51 urls -> ok:false)."""
        self.assertEqual(
            self.server.MAX_BATCH_URLS, 50,
            f"the batch cap must stay at 50, got: {self.server.MAX_BATCH_URLS}")
        payload = {
            "urls": [YT_URL] * 51,
            "selector": "best[height<=1080]/best",
            "mode": "video",
            "quality": "1080p",
            "title": "Test Video",
        }
        resp = self.client.post("/download", json=payload)
        data = resp.get_json(silent=True) or {}
        self.assertFalse(
            data.get("ok"), f"51 urls must still be rejected: {data}")


if __name__ == "__main__":
    unittest.main()
