@echo off
setlocal
set "ROOT=%~dp0"
set "PYTHONPATH=%ROOT%src;%PYTHONPATH%"
py -3 -m codex_observer serve %*
if errorlevel 1 pause
