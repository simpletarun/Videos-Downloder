@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title YouTube Quality Downloader - Setup

echo.
echo ============================================================
echo   YouTube Quality Downloader - Installer
echo ============================================================
echo.
echo Installing the YouTube Quality Downloader companion app ...
echo (this installs everything and makes the app start automatically)
echo.

rem ------------------------------------------------------------
rem Pick the interpreter that will run install.py:
rem   1. runtime\python\python.exe      - bundled private runtime
rem   2. runtime\python-embed.zip       - same runtime, extract it here
rem   3. py -3 / python / python3       - any system Python
rem ------------------------------------------------------------
if exist "runtime\python\python.exe" (
    set "PYEXE=runtime\python\python.exe"
    goto run
)

if not exist "runtime\python-embed.zip" goto system_python

echo Extracting the bundled Python runtime (one-time) ...
if not exist "runtime\python" mkdir "runtime\python"
tar -xf "runtime\python-embed.zip" -C "runtime\python"
if exist "runtime\python\python.exe" (
    set "PYEXE=runtime\python\python.exe"
    goto run
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Force 'runtime\python-embed.zip' 'runtime\python'"
if exist "runtime\python\python.exe" (
    set "PYEXE=runtime\python\python.exe"
    goto run
)

:system_python
py -3 install.py
if not errorlevel 1 goto done
python install.py
if not errorlevel 1 goto done
python3 install.py
if not errorlevel 1 goto done

echo.
echo ============================================================
echo   Setup did not finish successfully.
echo.
echo   If "Python was not found" appears above, the bundled Python
echo   runtime could not be set up (runtime\python-embed.zip is
echo   missing, could not be extracted, or the runtime did not
echo   run) and no system Python was found either.
echo.
echo   WHAT TO DO
echo   - Make sure you have the complete package (all files, not
echo     only this .bat file), then run this file again to retry.
echo   - If pip printed network errors above, check your internet
echo     connection or antivirus and try again.
echo   - Alternative: install Python from
echo   https://www.python.org/downloads/
echo   IMPORTANT: tick "Add Python to PATH" during installation,
echo   then run this file again.
echo ============================================================
echo.
pause
exit /b 1

:run
"%PYEXE%" install.py
if not errorlevel 1 goto done
echo.
echo The bundled Python runtime did not work - trying system Python ...
echo.
goto system_python

:done
echo.
echo You can now close this window.
pause
exit /b 0
