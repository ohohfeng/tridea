@echo off
cd /d "%~dp0"
python dev.py
exit /b %ERRORLEVEL%
