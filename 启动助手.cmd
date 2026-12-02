@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Python environment not found. Please follow README.md to install dependencies.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "main.py"
