@echo off
rem Lancement du chronométrage sous Windows (depuis le code source).
chcp 65001 >nul
cd /d "%~dp0"

if not exist venv\Scripts\python.exe (
  echo Lance d'abord install.bat
  pause
  exit /b 1
)

venv\Scripts\python app.py
pause
