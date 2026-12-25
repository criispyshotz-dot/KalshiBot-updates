@echo off
title Kalshi bot
cd /d "%~dp0"
if not exist bot.py goto notunzipped
set "PY=py -3"
%PY% -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 goto havepython
set "PY=python"
%PY% -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 goto havepython
echo Python 3.11 or newer is needed. Get it from https://www.python.org/downloads/
echo During the install, tick "Add python.exe to PATH" if you see it. Then open START again.
goto end
:havepython
if not exist .venv\Scripts\python.exe %PY% -m venv .venv
echo Getting things ready...
.venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto piperror
.venv\Scripts\python.exe -c "import tkinter" >nul 2>&1
if errorlevel 1 goto textmode
start "" .venv\Scripts\pythonw.exe app.py
exit /b
:textmode
echo The window version needs a part of Python that is missing, so this is the text version.
.venv\Scripts\python.exe start.py
goto end
:piperror
echo Couldn't install what the bot needs. Check your internet connection and try again.
goto end
:notunzipped
echo Right-click the zip file, choose "Extract All", then open START from the new folder.
:end
echo.
pause
