@echo off
rem Windows launcher for the codebase-profiler web UI (http://127.0.0.1:8766).
rem Double-click this file. First run creates .venv, installs requirements and downloads scc.
rem Needs Python 3.10+ and Git on PATH (winget install -e --id Python.Python.3.12 / Git.Git).
rem Optional: Mercurial / Perforce (p4) / Subversion (svn) on PATH for those tabs.
setlocal
cd /d "%~dp0"

where git >nul 2>nul || (echo Git is not installed or not on PATH. Install it: winget install -e --id Git.Git & pause & exit /b 1)

if not exist ".venv\Scripts\python.exe" (
  echo creating .venv ...
  where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
  if not exist ".venv\Scripts\python.exe" (echo Could not create .venv: install Python 3.12 from python.org or winget. & pause & exit /b 1)
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (echo pip install failed. & rmdir /s /q .venv & pause & exit /b 1)
)

rem scc (line counts): use the one on PATH, else download it once into .tools
where scc >nul 2>nul
if errorlevel 1 (
  if not exist ".tools\scc.exe" (
    echo downloading scc ...
    set "SCC_ARCH=x86_64"
    if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" set "SCC_ARCH=arm64"
    if not exist ".tools" mkdir ".tools"
    curl -fsSL "https://github.com/boyter/scc/releases/download/v3.7.0/scc_Windows_%SCC_ARCH%.zip" -o ".tools\scc.zip" || (echo scc download failed. Install it manually: winget install -e --id boyter.scc & pause & exit /b 1)
    tar -xf ".tools\scc.zip" -C ".tools" scc.exe || (echo could not unpack scc. & pause & exit /b 1)
    del ".tools\scc.zip" >nul 2>nul
  )
  set "PATH=%~dp0.tools;%PATH%"
)

if not exist "tokens" if not exist "secrets\tokens" (
  echo note: no tokens file - copy tokens.example to tokens and fill it, or paste a token in the UI.
)

git config --global core.longpaths true >nul 2>nul

echo starting UI on http://127.0.0.1:8766  (close this window to stop)
set PYTHONUNBUFFERED=1
".venv\Scripts\python.exe" extract_org_raw_data.py --ui %*
pause
