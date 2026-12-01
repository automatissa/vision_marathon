@echo off
rem Installation sous Windows depuis le code source (une seule fois).
rem Prérequis : Python 3.12 installé depuis https://www.python.org/downloads/
chcp 65001 >nul
cd /d "%~dp0"

set "PY=python"
py -3.12 -c "" >nul 2>nul && set "PY=py -3.12"

echo == Environnement Python (dossier venv)
%PY% -m venv venv || goto erreur
venv\Scripts\python -m pip install --upgrade pip || goto erreur
venv\Scripts\python -m pip install -r requirements.txt || goto erreur
venv\Scripts\python -c "import flask, serial, cv2, rapidocr_onnxruntime, waitress; print('Dépendances OK')" || goto erreur

echo.
echo Installation terminée. Lance maintenant start.bat
pause
exit /b 0

:erreur
echo.
echo ERREUR pendant l'installation. Vérifie que Python 3.12 est installé
echo (https://www.python.org/downloads/) puis relance install.bat
pause
exit /b 1
