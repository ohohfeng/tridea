@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
if errorlevel 1 exit /b 2
set "TRIDEA_REAL_PY=%~dp0.venv\Scripts\python.exe"
if defined TRIDEA_PYTHON set "TRIDEA_REAL_PY=%TRIDEA_PYTHON%"
if not exist "%TRIDEA_REAL_PY%" (
  echo Python unavailable. Create backend\.venv or set TRIDEA_PYTHON to an approved interpreter. 1>&2
  exit /b 2
)
REM Pending-delete staging: Python reads only the exact pending-delete key.
if defined TRIDEA_PENDING_DELETE_ENV_FILE goto pending_delete_configured
set "TRIDEA_PENDING_DELETE_ENV_FILE=%~dp0..\.env"
:pending_delete_configured
"%TRIDEA_REAL_PY%" -c "import os,sys;from run_app import port_free_cli;sys.argv=['run_app.py','--port-free',os.environ.get('TRIDEA_PORT','8010')];raise SystemExit(port_free_cli())"
if errorlevel 1 (
  echo Port is occupied or invalid. Existing processes were not touched. 1>&2
  exit /b 1
)
"%TRIDEA_REAL_PY%" -c "import os,uvicorn;uvicorn.run('app.main:app',host='127.0.0.1',port=int(os.environ.get('TRIDEA_PORT','8010')))"
exit /b %errorlevel%
