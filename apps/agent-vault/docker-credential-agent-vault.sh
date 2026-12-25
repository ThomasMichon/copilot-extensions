#!/bin/sh
slot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit
unset UV_PROJECT UV_PROJECT_ENVIRONMENT UV_NO_SYNC UV_NO_PROJECT UV_WORKING_DIR UV_FROZEN UV_NO_CACHE UV_LINK_MODE PYTHONPATH PYTHONHOME VIRTUAL_ENV PYTHONPYCACHEPREFIX __PYVENV_LAUNCHER__ UV_PYTHON UV_PYTHON_PREFERENCE UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON
if [ ! -f "$slot/uv.lock" ] || [ ! -f "$slot/.venv/pyvenv.cfg" ] || {
    [ ! -f "$slot/.venv/bin/python" ] && [ ! -f "$slot/.venv/Scripts/python.exe" ];
}; then
    printf 'Application is not staged; run the installer with --stage: %s\n' "$slot/install.sh" >&2
    exit 1
fi
_slot_posix="$slot"
_python="$_slot_posix/.venv/bin/python"
if [ ! -f "$_python" ]; then
    _python="$_slot_posix/.venv/Scripts/python.exe"
fi
_venv_bin=$(dirname -- "$_python")
PATH="${_venv_bin}${PATH:+:$PATH}"
export PATH
_pycache=""
_slot_parent=$(basename -- "$(dirname -- "$_slot_posix")")
case "$_slot_parent" in
    [Vv][Ee][Rr][Ss][Ii][Oo][Nn][Ss])
        _slot_ver=$(basename -- "$_slot_posix")
        _cache_root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit
        _pycache="$_cache_root/cache/python/$_slot_ver"
        ;;
esac
if command -v cygpath >/dev/null 2>&1; then
    slot=$(cygpath -w "$slot") || exit
    if [ -n "$_pycache" ]; then
        _pycache=$(cygpath -w "$_pycache") || exit
        case "$_pycache" in
            \\\\[?]\\*) ;;
            \\\\*)
                _p=${_pycache#?}; _p=${_p#?}
                _pycache='\\?\UNC\'"$_p"
                ;;
            *) _pycache='\\?\'"$_pycache" ;;
        esac
    fi
fi
if [ -n "$_pycache" ]; then
    exec "$_python" -I -X utf8 -X "pycache_prefix=$_pycache" "$slot/docker-credential-agent-vault.py" "$@"
fi
exec "$_python" -I -X utf8 -B "$slot/docker-credential-agent-vault.py" "$@"
