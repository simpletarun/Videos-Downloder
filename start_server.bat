@echo off
setlocal EnableExtensions
rem start_server.bat - launch the YouTube Quality Downloader companion server.
rem Interpreter: bundled runtime python first, then the project venv (.venv),
rem then whatever python is on PATH.

rem Always run from the directory containing this script (project root).
cd /d "%~dp0"

set "PYTHON="
if exist "runtime\python\python.exe" set "PYTHON=runtime\python\python.exe"
if not defined PYTHON if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
if not defined PYTHON set "PYTHON=python"

"%PYTHON%" server\server.py
