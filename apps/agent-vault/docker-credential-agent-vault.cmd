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
for %%F in (uv.lock .venv\pyvenv.cfg .venv\Scripts\python.exe) do (
    if not exist "%SLOT%\%%F" (
        >&2 echo Application is not staged; run the installer with --stage: "%SLOT%\install.cmd"
        exit /b 1
    )
)
set "PATH=%SLOT%\.venv\Scripts;%PATH%"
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
if not defined _PYCACHE goto run_no_cache
"%SLOT%\.venv\Scripts\python.exe" -I -X utf8 -X "pycache_prefix=%_PYCACHE%" "%SLOT%\docker-credential-agent-vault.py" %*
exit /b %errorlevel%
:run_no_cache
"%SLOT%\.venv\Scripts\python.exe" -I -X utf8 -B "%SLOT%\docker-credential-agent-vault.py" %*
exit /b %errorlevel%
