@echo off
cd /d "%~dp0\..\.."
if not exist "experiments\qq_bridge\.venv\Scripts\python.exe" (
  echo Please follow experiments\qq_bridge\README.md to install the test environment.
  pause
  exit /b 1
)
"experiments\qq_bridge\.venv\Scripts\python.exe" -m experiments.qq_bridge --mode live
pause
