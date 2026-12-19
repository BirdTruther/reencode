@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Setting up the Reencode desktop worker...
    py -3 -m venv .venv || python -m venv .venv || goto failed
)
".venv\Scripts\python.exe" -c "import webview" 2>nul || (
    ".venv\Scripts\python.exe" -m pip install pywebview==6.2.1 || goto failed
)
start "" ".venv\Scripts\pythonw.exe" "Reencode.pyw"
exit /b 0

:failed
echo Setup failed. Check Python 3.9 or newer and your internet connection.
pause
exit /b 1
