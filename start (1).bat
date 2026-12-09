@echo off
chcp 65001 >nul
cd /d "%~dp0"
python lol_tierlist.py %*
if errorlevel 1 py lol_tierlist.py %*
pause
