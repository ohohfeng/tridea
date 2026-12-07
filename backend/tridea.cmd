@echo off
rem tridea CLI -- Windows cmd / pwsh entry, runnable from ANY cwd.
rem
rem Usage (either form):
rem     X:\Workspace\tridea\backend\tridea.cmd  [group] [sub] [--flags] [--json]
rem     set PATH=X:\Workspace\tridea\backend;%PATH%  &&  tridea  [group] [sub] ...
rem
rem Interpreter: prefer backend/.venv from the public development guide, else fall back to
rem whatever python is on PATH. If neither has httpx the CLI fails loudly by itself
rem ("tridea CLI requires httpx: pip install httpx", exit code 2) -- no silent degradation.
rem
rem NOTE: this file and the extension-less "tridea" next to it (POSIX shell version) are two
rem shells over ONE implementation; all logic lives in tridea.py.
rem NOTE: this script does NOT touch the machine PATH (that needs registry-level env vars).
rem
rem Keep this file free of unquoted angle brackets -- cmd.exe parses them as redirection.
setlocal
set "TRIDEA_DIR=%~dp0"
set "TRIDEA_PY=%TRIDEA_DIR%.venv\Scripts\python.exe"
if exist "%TRIDEA_PY%" goto :run
set "TRIDEA_PY=python"
:run
"%TRIDEA_PY%" "%TRIDEA_DIR%tridea.py" %*
exit /b %ERRORLEVEL%
