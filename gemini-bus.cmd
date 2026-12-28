@echo off
setlocal DisableDelayedExpansion
set "PY="
set "BEST_KEY=0000.0000.0000.0.0"
set "UV_APPDATA="
if defined APPDATA set "UV_APPDATA=%APPDATA%"
if not defined UV_APPDATA if defined USERPROFILE set "UV_APPDATA=%USERPROFILE%\AppData\Roaming"
if not defined UV_APPDATA goto :after_uv
if not "%UV_APPDATA:~1,2%"==":\" goto :after_uv
for /d %%D in ("%UV_APPDATA%\uv\python\cpython-3.*-windows-*") do (
  set "UV_NAME=%%~nxD"
  set "CAND=%%~fD\python.exe"
  call :try_uv_dir
)
:after_uv
if not defined SystemRoot set "SystemRoot=C:\Windows"
if not "%SystemRoot:~1,2%"==":\" set "SystemRoot=C:\Windows"
if not defined PY (
  for /f "delims=" %%P in ('"%SystemRoot%\System32\where.exe" $PATH:python.exe 2^>nul') do (
    if not defined PY (
      set "CAND=%%~fP"
      call :try_where_py
    )
  )
)
if not defined PY (
  >&2 echo [gemini-subagent-win] Python 3.11+ not found. Check uv or Python installation.
  exit /b 1
)
if defined GEMINI_BUS_MCP goto :run_mcp
"%PY%" -I -B -X utf8 "%~dp0gemini_bus\run.py" %*
exit /b %errorlevel%

:run_mcp
set "GEMINI_BUS_MCP="
"%PY%" -I -B -u -X utf8 "%~dp0gemini_bus\run.py" %*
exit /b %errorlevel%

:try_uv_dir
set "PAT_RAW="
for /f "tokens=2 delims=-" %%V in ("%UV_NAME%") do (
  for /f "tokens=1,2,3 delims=." %%A in ("%%V") do (
    if not "%%V"=="%%A.%%B.%%C" exit /b 1
    set "MAJ=%%A"
    set "MIN=%%B"
    set "PAT_RAW=%%C"
  )
)
if not defined MAJ exit /b 1
if not defined MIN exit /b 1
if not defined PAT_RAW exit /b 1
set "PAT="
for /f "delims=abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ+_-" %%P in ("%PAT_RAW%") do set "PAT=%%P"
if not defined PAT exit /b 1
if not "%PAT:~0,1%"=="%PAT_RAW:~0,1%" exit /b 1
for /f "eol=| delims=0123456789" %%X in ("%MAJ%%MIN%%PAT%") do exit /b 1
rem Reject components that would be truncated in the fixed-width key.
if not "%MAJ:~4%%MIN:~4%%PAT:~4%"=="" exit /b 1
set "IS_FINAL=0"
if "%PAT%"=="%PAT_RAW%" set "IS_FINAL=1"
set "P_MAJ=0000%MAJ%"
set "P_MIN=0000%MIN%"
set "P_PAT=0000%PAT%"
set "ARCH_RANK=0"
if /I not "%UV_NAME:-windows-x86_64-=%"=="%UV_NAME%" set "ARCH_RANK=1"
if /I not "%UV_NAME:-windows-aarch64-=%"=="%UV_NAME%" set "ARCH_RANK=1"
set "KEY=%P_MAJ:~-4%.%P_MIN:~-4%.%P_PAT:~-4%.%IS_FINAL%.%ARCH_RANK%"
if "%KEY%" LSS "0003.0011.0000.0.0" exit /b 1
if "%KEY%" LEQ "%BEST_KEY%" exit /b 1
call :try_py
if errorlevel 1 exit /b 1
set "BEST_KEY=%KEY%"
exit /b 0

:try_where_py
if not defined CAND exit /b 1
if not "%CAND:~1,2%"==":\" exit /b 1
if /I not "%CAND:\Microsoft\WindowsApps\=%"=="%CAND%" exit /b 1
if /I not "%CAND:\.venv\Scripts\=%"=="%CAND%" exit /b 1
if /I not "%CAND:\venv\Scripts\=%"=="%CAND%" exit /b 1
if /I not "%CAND:\node_modules\.bin\=%"=="%CAND%" exit /b 1
if /I not "%CAND:plugin_cli_shims=%"=="%CAND%" exit /b 1
for %%C in (".\python.exe") do if /I "%%~fC"=="%CAND%" exit /b 1
goto :try_py

:try_py
if not exist "%CAND%" exit /b 1
"%CAND%" -I -B -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" <nul >nul 2>nul
if errorlevel 1 exit /b 1
if not errorlevel 0 exit /b 1
set "PY=%CAND%"
exit /b 0
