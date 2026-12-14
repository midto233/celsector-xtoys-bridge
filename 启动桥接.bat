@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title CelSector - XToys Bridge v16.5
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set XTOYS_BAT=1
rem v15.6: -B + this env var: never write __pycache__ (no junk files on other PCs).
set PYTHONDONTWRITEBYTECODE=1
rem ASCII only in this file: cmd.exe desyncs on long multibyte lines.
rem All Chinese text is printed by xtoys_bridge.py.
rem v15.3: open the game FIRST. If CelSector.exe is not running, the bridge
rem prints "no game" and exits at once; this file only pauses.
rem Errors during a running session still show a menu: R = retry, Q = quit.

set "PY="
rem Prefer the bundled runtime next to this file; fall back to a system Python.
if exist "%~dp0_runtime\python.exe" (
  "%~dp0_runtime\python.exe" -B -c "import numpy" >nul 2>&1
  if not errorlevel 1 set "PY=%~dp0_runtime\python.exe"
)
if not defined PY for %%p in (python.exe) do if exist "%%~$PATH:p" set "PY=%%~$PATH:p"
if not defined PY for %%p in (py.exe) do if exist "%%~$PATH:p" set "PY=%%~$PATH:p"
if not defined PY goto :nopy

for %%f in (xtoys_bridge.py ndscan.py locate.py chainfind.py) do if not exist "%~dp0%%f" goto :nofile

"%PY%" -B "%~dp0xtoys_bridge.py"
set "RC=%ERRORLEVEL%"
echo.
echo Press any key to close.
pause >nul
exit /b %RC%

:nopy
echo [ERROR] Python not found.
echo   looked for: python.exe / py.exe on PATH
echo.
pause
exit /b 1

:nofile
echo [ERROR] A required .py file is missing in this folder.
echo   dir: %~dp0
echo   need all 4: xtoys_bridge.py ndscan.py locate.py chainfind.py
echo.
pause
exit /b 1
