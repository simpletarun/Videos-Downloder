#!/bin/bash
# Removes the automatic-start registration. Downloads and .venv are kept.
cd "$(cd "$(dirname "$0")" && pwd)" || exit 1

echo
echo "Removing the automatic start registration ..."
echo "(your downloaded files and the .venv are kept)"
echo

if ! command -v python3 >/dev/null 2>&1; then
    echo "Python 3 was not found - please install it first:"
    echo "  https://www.python.org/downloads/"
    echo "  (Debian/Ubuntu: sudo apt install python3)"
    exit 1
fi

python3 install.py --uninstall
status=$?

if [ "$status" -eq 0 ]; then
    echo
    echo "Done - you can close this window."
fi
exit "$status"
