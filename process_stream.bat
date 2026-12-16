@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" process_stream.py %*
