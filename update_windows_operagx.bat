@echo off
cd /d "%~dp0"
set "PY="
rem 1) the Python launcher "py" (installed with Python from python.org)
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
rem 2) a real "python" on PATH (not the Microsoft Store shortcut)
if not defined PY python -c "import sys" >nul 2>nul && set "PY=python"
rem 3) the usual install folders
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY for /d %%D in ("C:\Program Files\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY (
  echo.
  echo Python est introuvable sur ce PC.
  echo Installe-le depuis https://www.python.org/downloads/ en cochant "Add Python to PATH",
  echo puis relance ce fichier.
  pause
  exit /b 1
)
echo Using %PY%
echo Installing requirements (first run only takes a minute)...
%PY% -m pip install -q --no-warn-script-location -r requirements.txt
echo Opening Opera GX to check Lola for NEW material only...
%PY% lola_export.py --opera --update
echo.
echo The list of what is new is in lola_export\CLAUDE_UPLOAD\00_NOUVEAUTES.md
pause
