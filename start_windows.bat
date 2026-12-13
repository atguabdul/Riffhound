@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=python
set PYW=pythonw
where py >nul 2>nul && (set PY=py& set PYW=pyw)
if not exist ".deps_ok" (
  echo Installing libraries, first run only...
  %PY% -m pip install --quiet --disable-pip-version-check -r requirements.txt && echo ok> .deps_ok
)
start "" %PYW% riffhound.py || %PY% riffhound.py
