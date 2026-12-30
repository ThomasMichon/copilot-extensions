@echo off
setlocal EnableExtensions DisableDelayedExpansion
for %%I in ("%~dp0.") do set "SLOT=%%~fI"
set "UV_PROJECT="
set "UV_PROJECT_ENVIRONMENT="
set "UV_NO_SYNC="
set "UV_NO_PROJECT="
set "UV_WORKING_DIR="
set "UV_FROZEN="
set "UV_NO_CACHE="
set "UV_LINK_MODE="
set "PYTHONPATH="
set "PYTHONHOME="
set "VIRTUAL_ENV="
set "PYTHONPYCACHEPREFIX="
set "__PYVENV_LAUNCHER__="
set "UV_PYTHON="
set "UV_PYTHON_PREFERENCE="
set "UV_MANAGED_PYTHON="
set "UV_NO_MANAGED_PYTHON="
for %%I in ("%SLOT%\..\..") do set "_APP_ROOT=%%~fI"
for %%B in ("%SLOT%") do set "_SLOT_DRV=%%~dB"
set "_UV_DRV="
if defined UV_CACHE_DIR if "%UV_CACHE_DIR: =%"=="" set "UV_CACHE_DIR="
if defined UV_CACHE_DIR for %%A in ("%UV_CACHE_DIR%") do set "_UV_DRV=%%~dA"
if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%_APP_ROOT%\cache\uv"
if defined _UV_DRV if defined _SLOT_DRV if /I not "%_UV_DRV%"=="%_SLOT_DRV%" set "UV_CACHE_DIR=%_APP_ROOT%\cache\uv"
set "UV_NO_CACHE=0"
set "_APP_ROOT="
set "_SLOT_DRV="
set "_UV_DRV="
set "_PYCACHE="
for %%I in ("%SLOT%\..") do set "_SLOT_PARENT=%%~nxI"
if /I not "%_SLOT_PARENT%"=="versions" goto pycache_done
for %%I in ("%SLOT%") do set "_SLOT_VER=%%~nxI"
for %%I in ("%SLOT%\..\..") do set "_CACHE_APP_ROOT=%%~fI"
if "%_CACHE_APP_ROOT:~-1%"=="\" set "_CACHE_APP_ROOT=%_CACHE_APP_ROOT:~0,-1%"
if "%_CACHE_APP_ROOT:~0,4%"=="\\?\" goto pycache_ext
if "%_CACHE_APP_ROOT:~0,2%"=="\\" goto pycache_unc
set "_PYCACHE=\\?\%_CACHE_APP_ROOT%\cache\python\%_SLOT_VER%"
goto pycache_done
:pycache_unc
set "_PYCACHE=\\?\UNC\%_CACHE_APP_ROOT:~2%\cache\python\%_SLOT_VER%"
goto pycache_done
:pycache_ext
set "_PYCACHE=%_CACHE_APP_ROOT%\cache\python\%_SLOT_VER%"
:pycache_done
set "_SLOT_PARENT="
set "_SLOT_VER="
set "_CACHE_APP_ROOT="
if defined _PYCACHE set "PYTHONPYCACHEPREFIX=%_PYCACHE%"
set "_PYCACHE="
set "_COMPILE_ARG="
if "%SLOT:~219,1%"=="" if not exist "%SLOT%\.venv\pyvenv.cfg" set "_COMPILE_ARG=--compile-bytecode"
if exist "%SLOT%\uv.lock" goto source_lock_ready
uv lock --managed-python --project "%SLOT%"
if errorlevel 1 exit /b %errorlevel%
:source_lock_ready
uv run --locked --no-dev --no-editable --link-mode hardlink --managed-python %_COMPILE_ARG% --project "%SLOT%" python -I -X utf8 -B "%SLOT%\install.py" %*
exit /b %errorlevel%
