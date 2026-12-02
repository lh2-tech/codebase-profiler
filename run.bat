@echo off
rem Windows launcher for the codebase-profiler web UI (http://127.0.0.1:8766).
rem Double-click this file. First run creates .venv, installs requirements and downloads scc.
rem Git and Python 3.10+ are installed with winget automatically if missing.
rem Optional: Mercurial / Perforce (p4) / Subversion (svn) on PATH for those tabs.
setlocal
cd /d "%~dp0"

rem ---- prerequisites: install Git and Python 3.10+ with winget if missing ----
where git >nul 2>nul
if errorlevel 1 call :need Git.Git "Git" || exit /b 1
where git >nul 2>nul
if errorlevel 1 if exist "%ProgramFiles%\Git\cmd\git.exe" set "PATH=%ProgramFiles%\Git\cmd;%PATH%"
where git >nul 2>nul || (echo Git was installed but is not visible yet. Close this window and double-click again. & pause & exit /b 1)

set "PY="
call :findpy
if not defined PY (
  call :need Python.Python.3.12 "Python 3.12" || exit /b 1
  if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PATH=%LocalAppData%\Programs\Python\Python312;%LocalAppData%\Programs\Python\Python312\Scripts;%PATH%"
  call :findpy
)
if not defined PY (echo Python 3.10+ was installed but is not visible yet. Close this window and double-click again. & pause & exit /b 1)

if not exist ".venv\Scripts\python.exe" (
  echo creating .venv ...
  %PY% -m venv .venv
  if not exist ".venv\Scripts\python.exe" (echo Could not create .venv. & pause & exit /b 1)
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

goto :eof

:findpy
for %%C in ("py -3" "python") do if not defined PY (
  %%~C -c "import sys;sys.exit(sys.version_info<(3,10))" >nul 2>nul && set "PY=%%~C"
)
goto :eof

:need
echo %~2 not found - installing with winget ...
where winget >nul 2>nul || (echo winget is not available. Install %~2 manually, then double-click again. & pause & exit /b 1)
winget install -e --id %1 --silent --accept-package-agreements --accept-source-agreements
if errorlevel 1 (echo Could not install %~2 automatically. Install it manually, then double-click again. & pause & exit /b 1)
exit /b 0
