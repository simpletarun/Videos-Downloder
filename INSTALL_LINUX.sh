#!/bin/bash
# One-click installer for Linux - run from a terminal or double-click in a
# file manager.
cd "$(cd "$(dirname "$0")" && pwd)" || exit 1

echo
echo "Installing the YouTube Quality Downloader companion app ..."
echo "(this installs everything and makes the app start automatically)"
echo

if ! command -v python3 >/dev/null 2>&1; then
    echo "============================================================"
    echo "  Python 3 was not found."
    echo
    echo "  On Debian/Ubuntu:  sudo apt install python3 python3-venv"
    echo "  (or install python3 with your distribution's package manager,"
    echo "   e.g. dnf install python3 / pacman -S python)"
    echo
    echo "  Then run this file again."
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
