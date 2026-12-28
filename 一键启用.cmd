@echo off
setlocal DisableDelayedExpansion
if not defined SystemRoot set "SystemRoot=C:\Windows"
if not "%SystemRoot:~1,2%"==":\" set "SystemRoot=C:\Windows"
"%SystemRoot%\System32\chcp.com" 65001 >nul 2>nul
set "SCRIPT_DIR=%~dp0"

:attach_loop
if "%~1"=="" goto :enable
set "TARGET=%~f1"
:strip_bs
if "%TARGET%"=="\" goto :strip_done
if "%TARGET:~1%"==":\" goto :strip_done
if not "%TARGET:~-1%"=="\" goto :strip_done
set "TARGET=%TARGET:~0,-1%"
goto :strip_bs
:strip_done
set "GEMINI_BUS_ATTACH_DIR=%TARGET%"
pushd "%SCRIPT_DIR%" || goto :failed
call "%SCRIPT_DIR%gemini-bus.cmd" attach --from-env
set "RC=%errorlevel%"
popd
set "GEMINI_BUS_ATTACH_DIR="
if not "%RC%"=="0" goto :attach_failed
shift /1
goto :attach_loop

:enable
pushd "%SCRIPT_DIR%" || goto :failed
call "%SCRIPT_DIR%gemini-bus.cmd" install-startup
set "RC=%errorlevel%"
if not "%RC%"=="0" goto :enable_failed
call "%SCRIPT_DIR%gemini-bus.cmd" start
set "RC=%errorlevel%"
if not "%RC%"=="0" goto :enable_failed
echo.
call "%SCRIPT_DIR%gemini-bus.cmd" doctor
set "RC=%errorlevel%"
if not "%RC%"=="0" goto :enable_failed
popd
echo.
echo 1. 确保主 Gemini Desktop 已打开并登录。
echo 2. 在 Antigravity 注册 gemini-subagent MCP（指向 gemini-subagent-mcp.cmd）后刷新。
echo 3. 若 Task Mode 请求访问目录，请在主 Gemini 对话中核对目录后点击「允许」。
pause
exit /b 0

:attach_failed
pause
exit /b %RC%

:enable_failed
popd
pause
exit /b %RC%

:failed
pause
exit /b 1
