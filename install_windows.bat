@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Riffhound Setup
set PY=python
where py >nul 2>nul && set PY=py
%PY% --version >nul 2>nul || goto nopython
echo.
echo  Installing Riffhound...
echo.
%PY% -m pip install --disable-pip-version-check -r requirements.txt || goto fail
echo ok> .deps_ok
%PY% riffhound.py --install || goto fail
echo.
echo  Done. Open Riffhound from your Desktop or the Start menu.
echo.
pause
exit /b
:nopython
echo.
echo  Python is not installed. Get it from https://www.python.org/downloads/
echo  and tick "Add Python to PATH" during setup, then run this file again.
echo.
pause
exit /b
:fail
echo.
echo  Something went wrong. Copy the messages above and report them.
echo.
pause
