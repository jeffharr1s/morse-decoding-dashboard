@echo off
set TARGET=D:\dev\morse

if not exist "%TARGET%\venv\Scripts\pythonw.exe" (
    echo Environment not found. Run setup_morse.bat first.
    pause
    exit /b 1
)
if not exist "%TARGET%\morse_dashboard.py" (
    echo morse_dashboard.py not found in %TARGET%.
    pause
    exit /b 1
)

start "" "%TARGET%\venv\Scripts\pythonw.exe" "%TARGET%\morse_dashboard.py"