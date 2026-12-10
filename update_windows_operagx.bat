@echo off
cd /d "%~dp0"
echo Installing requirements (first run only takes a minute)...
python -m pip install -q --no-warn-script-location -r requirements.txt
echo Opening Opera GX to check Lola for NEW material only...
python lola_export.py --opera --update
echo.
echo The list of what is new is in lola_export\CLAUDE_UPLOAD\00_NOUVEAUTES.md
pause
