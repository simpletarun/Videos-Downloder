#!/usr/bin/env bash
# start_server.sh - launch the YouTube Quality Downloader companion server.
# Prefers the project's own virtualenv (.venv) and falls back to system python3.
set -e

# Always run from the directory containing this script (project root).
cd "$(dirname "$0")"

# Pick the interpreter: venv python first, then system python3.
if [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"
else
    PYTHON="python3"
fi

exec "$PYTHON" server/server.py
