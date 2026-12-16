@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo First run: setting things up...
    call setup.bat || exit /b 1
)
rem Logs appear in this window. Close it (or press Ctrl+C) to stop the app.
rem Options:  studio.bat --debug   (also log every web request)    studio.bat --port 8080    studio.bat --no-browser
".venv\Scripts\python.exe" studio.py %*
pause
