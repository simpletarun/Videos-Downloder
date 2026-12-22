#!/usr/bin/env bash
# Update yt-dlp (and Flask) inside this project's virtual environment.
# Run this when videos start failing with "This video is not available" -
# YouTube changes its internals often and old yt-dlp versions break.
# Usage:  ./update_ytdlp.sh
set -e
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
else
    PY="python3"
fi

echo "Updating yt-dlp + flask using: $PY"
"$PY" -m pip install -U yt-dlp flask
"$PY" -c "import yt_dlp; print('yt-dlp is now:', yt_dlp.version.__version__)"
echo "Done. Restart the companion server (start_server.sh) afterwards."
