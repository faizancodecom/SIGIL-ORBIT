@echo off
setlocal enabledelayedexpansion
title SIGIL-ORBIT Studio
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8010"

echo ============================================================
echo   SIGIL-ORBIT Studio - Start (PC and Mobile)
echo ============================================================
echo.

rem ---------- find Python ----------
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
  where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo [ERROR] Python was not found.
  echo         Install Python from https://www.python.org/downloads/
  echo         and tick "Add Python to PATH" during installation.
  echo.
  pause
  exit /b 1
)

rem ---------- dependencies (first run only) ----------
%PY% -c "import numpy, PIL, scipy" >nul 2>&1
if errorlevel 1 (
  echo [SETUP] First run: installing numpy, Pillow and scipy...
  %PY% -m pip install --quiet --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Installation failed. Check the internet or run manually:
    echo         %PY% -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
  )
)

rem ---------- LAN IP for mobile ----------
set "LANIP="
%PY% -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0])" > "%TEMP%\sigil_ip.txt" 2>nul
if exist "%TEMP%\sigil_ip.txt" set /p LANIP=<"%TEMP%\sigil_ip.txt"
del "%TEMP%\sigil_ip.txt" >nul 2>&1

echo.
echo   PC browser : http://127.0.0.1:%PORT%
if defined LANIP (
  echo   Mobile URL : http://%LANIP%:%PORT%
  echo                ^(phone must be on the same Wi-Fi^)
) else (
  echo   Mobile URL : http://^<PC-WiFi-IP^>:%PORT%   ^(find the PC IP in Wi-Fi settings^)
)
echo.
echo   Mobile tips:
echo     - "Take Camera Photo" works over plain HTTP.
echo     - "Live Camera Scan" opens a square viewfinder popup; keep all
echo       corner bullseyes inside the square and press "Capture & Scan".
echo     - If the camera is denied or missing, use "Take Camera Photo".
echo     - Print or display the code at 100%% size, never "fit to A4".
echo.
echo   Press Ctrl+C in this window to stop the server.
echo ============================================================
echo.

if not defined SIGIL_NO_BROWSER start "" cmd /c "timeout /t 3 >nul & start "" http://127.0.0.1:%PORT%"
%PY% sigil_code.py serve %PORT%

echo.
echo Server stopped.
pause
