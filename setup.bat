@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
echo ============================================================
echo   Shorts Studio - one-time setup (safe to run again)
echo ============================================================

rem ---- 1. Python 3.11+ ---------------------------------------------------
set "PY="
where py >nul 2>nul && py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [X] Python 3.11 or newer not found.
    echo     Install it with:  winget install Python.Python.3.11
    echo     then close this window and run setup.bat again.
    pause & exit /b 1
)
for /f "delims=" %%v in ('%PY% --version') do echo [OK] %%v

rem ---- 2. Virtual environment + packages ----------------------------------
if not exist ".venv\Scripts\python.exe" (
    echo [..] Creating the Python environment ^(.venv^)...
    %PY% -m venv .venv || (echo [X] Could not create .venv & pause & exit /b 1)
)
echo [..] Installing / updating packages ^(first time takes a few minutes^)...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt -q || (echo [X] Package install failed, see the error above & pause & exit /b 1)
echo [OK] Packages installed

rem ---- 3. ffmpeg -----------------------------------------------------------
".venv\Scripts\python.exe" -c "from shorts.ffmpeg import find_tool; print('[OK] ffmpeg:', find_tool('ffmpeg'))" 2>nul
if errorlevel 1 (
    echo [!] ffmpeg not found. Installing it with winget...
    winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
    ".venv\Scripts\python.exe" -c "from shorts.ffmpeg import find_tool; print('[OK] ffmpeg:', find_tool('ffmpeg'))" 2>nul || echo [X] ffmpeg still not found. Install it manually: winget install Gyan.FFmpeg
)

rem ---- 4. Gemini API key (.env) -------------------------------------------
if not exist ".env" copy ".env.example" ".env" >nul
".venv\Scripts\python.exe" -c "from dotenv import dotenv_values; import sys; sys.exit(0 if (dotenv_values('.env').get('GEMINI_API_KEY') or '').strip() else 1)"
if errorlevel 1 (
    echo.
    echo [!] No Gemini API key yet. Get a free one at https://aistudio.google.com/apikey
    set /p "KEY=    Paste your key here and press Enter (or just Enter to skip): "
    if defined KEY (
        ".venv\Scripts\python.exe" -c "import re,sys; p='.env'; s=open(p,encoding='utf-8').read(); s=re.sub(r'(?m)^GEMINI_API_KEY=.*$', 'GEMINI_API_KEY='+sys.argv[1], s) if 'GEMINI_API_KEY=' in s else s+'\nGEMINI_API_KEY='+sys.argv[1]+'\n'; open(p,'w',encoding='utf-8').write(s)" "!KEY!"
        echo [OK] Key saved in .env
    ) else (
        echo [!] Skipped. Open .env later and paste the key after GEMINI_API_KEY=
    )
) else (
    echo [OK] Gemini API key found in .env
)

if not exist "work" mkdir work
if not exist "output" mkdir output
echo.
echo ============================================================
echo   Setup done. Start the app with:  studio.bat
echo   (or in VS Code: Run and Debug ^> "Shorts Studio")
echo ============================================================
pause
