@echo off
setlocal EnableExtensions DisableDelayedExpansion
for %%I in ("%~dp0.") do set "SLOT=%%~fI"
set "UV_PROJECT="
set "UV_PROJECT_ENVIRONMENT="
set "UV_NO_SYNC="
set "UV_NO_PROJECT="
set "UV_WORKING_DIR="
set "UV_FROZEN="
set "PYTHONPATH="
set "PYTHONHOME="
set "VIRTUAL_ENV="
set "UV_PYTHON="
set "UV_PYTHON_PREFERENCE="
set "UV_MANAGED_PYTHON="
set "UV_NO_MANAGED_PYTHON="
for %%I in ("%SLOT%\..\..") do set "_APP_ROOT=%%~fI"
for %%B in ("%SLOT%") do set "_SLOT_DRV=%%~dB"
set "_UV_DRV="
if defined UV_CACHE_DIR for %%A in ("%UV_CACHE_DIR%") do set "_UV_DRV=%%~dA"
if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%_APP_ROOT%\cache\uv"
if defined _UV_DRV if defined _SLOT_DRV if /I not "%_UV_DRV%"=="%_SLOT_DRV%" set "UV_CACHE_DIR=%_APP_ROOT%\cache\uv"
set "_APP_ROOT="
set "_SLOT_DRV="
set "_UV_DRV="
for %%F in (uv.lock .venv\pyvenv.cfg .venv\Scripts\python.exe) do (
    if not exist "%SLOT%\%%F" (
        >&2 echo Application is not staged; run the installer with --stage: "%SLOT%\install.cmd"
        exit /b 1
    )
)
uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project "%SLOT%" python -I -X utf8 -B "%SLOT%\agent-pull-requests-service.py" %*
exit /b %errorlevel%
