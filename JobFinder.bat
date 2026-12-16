@echo off
REM Double-click this to open the JobFinder dashboard.
REM It starts a local server on 127.0.0.1:8765 and opens your browser.
REM Close this window to stop it.
cd /d "%~dp0"
echo Starting JobFinder...
python -m jobfinder serve
pause
