@echo off
REM ============================================================
REM  Morse Dashboard - one-time setup for D:\dev\morse
REM  Creates the folder, a private Python environment (venv),
REM  installs numpy + sounddevice, copies the app, and runs it.
REM ============================================================

set TARGET=D:\dev\morse

echo.
echo [1/5] Creating %TARGET% ...
if not exist "%TARGET%" mkdir "%TARGET%"

echo [2/5] Checking Python ...
python --version >nul 2>&1
if errorlevel 1 (
    echo.
    echo ERROR: Python was not found on PATH.
    echo Install Python from python.org and check "Add Python to PATH",
    echo then run this file again.
    pause
    exit /b 1
)

echo [3/5] Creating virtual environment ...
if not exist "%TARGET%\venv" (
    python -m venv "%TARGET%\venv"
)

echo [4/5] Installing numpy and sounddevice ...
"%TARGET%\venv\Scripts\python.exe" -m pip install --upgrade pip
"%TARGET%\venv\Scripts\python.exe" -m pip install numpy sounddevice
if errorlevel 1 (
    echo.
    echo ERROR: package install failed. Check your internet connection.
    pause
    exit /b 1
)

echo [5/5] Copying the app ...
if exist "%~dp0morse_dashboard.py" (
    copy /Y "%~dp0morse_dashboard.py" "%TARGET%\morse_dashboard.py" >nul
) else (
    if not exist "%TARGET%\morse_dashboard.py" (
        echo.
        echo WARNING: morse_dashboard.py was not found next to this
        echo setup file. Put it in %TARGET% manually, then use
        echo run_morse.bat to start the app.
        pause
        exit /b 0
    )
)

echo.
echo Setup complete. Launching the dashboard ...
"%TARGET%\venv\Scripts\python.exe" "%TARGET%\morse_dashboard.py"
pause
