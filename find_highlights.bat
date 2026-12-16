@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" find_highlights.py %*
