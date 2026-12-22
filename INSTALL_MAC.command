#!/bin/bash
# One-click installer for macOS - double-click this file in Finder.
cd "$(cd "$(dirname "$0")" && pwd)" || exit 1

echo
echo "Installing the YouTube Quality Downloader companion app ..."
echo "(this installs everything and makes the app start automatically)"
echo

if ! command -v python3 >/dev/null 2>&1; then
    echo "============================================================"
    echo "  Python 3 was not found on this Mac."
    echo
    echo "  Please install Python from:"
    echo "    https://www.python.org/downloads/"
    echo "  (or open Terminal and run:  xcode-select --install )"
    echo
    echo "  Then double-click this file again."
    echo "============================================================"
    echo
    exit 1
fi

python3 install.py
status=$?

if [ "$status" -eq 0 ]; then
    echo
    echo "Setup complete - you can close this window."
fi
exit "$status"
