@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo First run: setting things up...
    call setup.bat || exit /b 1
)
rem Makes a private web link + password, so you and your friend can open Shorts Studio from anywhere.
rem Close this window (or press Ctrl+C) to stop sharing.
".venv\Scripts\python.exe" studio.py --share --no-browser %*
pause
