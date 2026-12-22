@echo off
setlocal EnableExtensions
REM Update yt-dlp (and Flask) inside this project's Python environment.
REM Run this when videos start failing with "This video is not available" -
REM YouTube changes its internals often and old yt-dlp versions break.
REM Usage:  update_ytdlp.bat

cd /d "%~dp0"

set "PY="
if exist "runtime\python\python.exe" set "PY=runtime\python\python.exe"
if not defined PY if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY set "PY=python"

echo Updating yt-dlp + flask using: %PY%
"%PY%" -m pip install -U yt-dlp flask
if not errorlevel 1 goto updated
echo.
echo ============================================================
echo   The update did not finish successfully.
echo.
echo   Most common causes:
echo   - No internet connection (pip could not reach pypi.org).
echo   - The Python environment has never been set up - run
echo     INSTALL_WINDOWS.bat once first, then try again.
echo ============================================================
echo.
pause
exit /b 1

:updated
"%PY%" -c "import yt_dlp; print('yt-dlp is now:', yt_dlp.version.__version__)"
echo Done. Restart the companion server (start_server.bat) afterwards.
pause
