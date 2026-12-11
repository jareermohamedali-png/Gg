@echo off
cd /d "%~dp0"
set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>nul && set "PY=python"
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY for /d %%D in ("C:\Program Files\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY (
  echo Python est introuvable sur ce PC. Installe-le depuis https://www.python.org/downloads/
  pause
  exit /b 1
)
echo Using %PY%
%PY% -m pip install -q --no-warn-script-location -r requirements.txt
echo Ouverture d'Opera GX sur eCampus (cours : Analyse des organisations)...
%PY% ecampus_export.py --opera --debug --course "Analyse des organisations"
echo.
echo Le cours est dans lola_export\CLAUDE_UPLOAD\EC_...md et les fichiers dans lola_export\files\ecampus\
pause
