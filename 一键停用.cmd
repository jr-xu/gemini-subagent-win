@echo off
setlocal DisableDelayedExpansion
if not defined SystemRoot set "SystemRoot=C:\Windows"
if not "%SystemRoot:~1,2%"==":\" set "SystemRoot=C:\Windows"
"%SystemRoot%\System32\chcp.com" 65001 >nul 2>nul
pushd "%~dp0" || goto :failed
call "%~dp0gemini-bus.cmd" stop
set "STOP_RC=%errorlevel%"
if not "%STOP_RC%"=="0" echo 警告：停止超时或未能确认后台已退出，将继续移除登录自启项。
call "%~dp0gemini-bus.cmd" uninstall-startup
set "RC=%errorlevel%"
if "%RC%"=="0" set "RC=%STOP_RC%"
popd
echo.
pause
exit /b %RC%

:failed
pause
exit /b 1
