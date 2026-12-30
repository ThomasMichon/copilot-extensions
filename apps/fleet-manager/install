#!/bin/sh
# installer-uv-selection: absolute/v1
installer_uv="${COPILOT_INSTALLER_UV:-uv}"
slot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit
unset UV_PROJECT UV_PROJECT_ENVIRONMENT UV_NO_SYNC UV_NO_PROJECT UV_WORKING_DIR UV_FROZEN UV_NO_CACHE UV_LINK_MODE PYTHONPATH PYTHONHOME VIRTUAL_ENV PYTHONPYCACHEPREFIX __PYVENV_LAUNCHER__ UV_PYTHON UV_PYTHON_PREFERENCE UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON
_uv_cache_defaulted=""
if [ -z "${UV_CACHE_DIR:-}" ]; then
    root=$(CDPATH= cd -- "$slot/../.." && pwd) || exit
    UV_CACHE_DIR="$root/cache/uv"
    _uv_cache_defaulted=1
fi
_slot_posix="$slot"
_compile_arg=--compile-bytecode
if [ -f "$_slot_posix/.venv/pyvenv.cfg" ]; then _compile_arg=""; fi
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
    if [ "${#slot}" -ge 220 ]; then _compile_arg=""; fi
    _cache_abs=$(cygpath -wa "$UV_CACHE_DIR") || exit
    UV_CACHE_DIR=$(cygpath -w "$UV_CACHE_DIR") || exit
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
    _s="$slot"
    case "$_s" in
        \\\\[?]\\[Uu][Nn][Cc]\\*) _s="\\${_s#\\\\[?]\\[Uu][Nn][Cc]}" ;;
        \\\\[?]\\*) _s="${_s#\\\\[?]\\}" ;;
    esac
    _c="$_cache_abs"
    case "$_c" in
        \\\\[?]\\[Uu][Nn][Cc]\\*) _c="\\${_c#\\\\[?]\\[Uu][Nn][Cc]}" ;;
        \\\\[?]\\*) _c="${_c#\\\\[?]\\}" ;;
    esac
    _override_cache=""
    case "$_s" in
        [A-Za-z]:*)
            case "$_c" in
                [A-Za-z]:*)
                    case "${_s%%:*}:${_c%%:*}" in
                        [Aa]:[Aa]|[Bb]:[Bb]|[Cc]:[Cc]|[Dd]:[Dd]|[Ee]:[Ee]|[Ff]:[Ff]|[Gg]:[Gg]|[Hh]:[Hh]|[Ii]:[Ii]|[Jj]:[Jj]|[Kk]:[Kk]|[Ll]:[Ll]|[Mm]:[Mm]|[Nn]:[Nn]|[Oo]:[Oo]|[Pp]:[Pp]|[Qq]:[Qq]|[Rr]:[Rr]|[Ss]:[Ss]|[Tt]:[Tt]|[Uu]:[Uu]|[Vv]:[Vv]|[Ww]:[Ww]|[Xx]:[Xx]|[Yy]:[Yy]|[Zz]:[Zz]) ;;
                        *) _override_cache=1 ;;
                    esac
                    ;;
                *) _override_cache=1 ;;
            esac
            ;;
        \\\\*)
            case "$_c" in
                \\\\*)
                    _sr="${_s#\\\\}"; _sh="${_sr%%\\*}"; _sr="${_sr#*\\}"; _ss="${_sr%%\\*}"
                    _cr="${_c#\\\\}"; _ch="${_cr%%\\*}"; _cr="${_cr#*\\}"; _cs="${_cr%%\\*}"
                    if [ "$(printf "%s\%s" "$_sh" "$_ss" | tr "A-Z" "a-z")" != "$(printf "%s\%s" "$_ch" "$_cs" | tr "A-Z" "a-z")" ]; then
                        _override_cache=1
                    fi
                    ;;
                *) _override_cache=1 ;;
            esac
            ;;
    esac
    if [ -n "$_override_cache" ]; then
        root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit
        UV_CACHE_DIR=$(cygpath -w "$root/cache/uv") || exit
    fi
else
    if [ -z "$_uv_cache_defaulted" ]; then
        _cp="$UV_CACHE_DIR"
        case "$_cp" in
            *[![:space:]]*)
                while [ ! -e "$_cp" ] && [ "$_cp" != "/" ] && [ "$_cp" != "." ]; do
                    _next=$(dirname -- "$_cp")
                    [ "$_next" = "$_cp" ] && break
                    _cp="$_next"
                done
                _slot_dev=$(stat -L -c "%d" -- "$_slot_posix" 2>/dev/null || stat -L -f "%d" -- "$_slot_posix" 2>/dev/null || true)
                _cache_dev=$(stat -L -c "%d" -- "$_cp" 2>/dev/null || stat -L -f "%d" -- "$_cp" 2>/dev/null || true)
                if [ -z "$_slot_dev" ] || [ -z "$_cache_dev" ] || [ "$_slot_dev" != "$_cache_dev" ]; then
                    root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit
                    UV_CACHE_DIR="$root/cache/uv"
                fi
                ;;
            *)
                root=$(CDPATH= cd -- "$_slot_posix/../.." && pwd) || exit
                UV_CACHE_DIR="$root/cache/uv"
                ;;
        esac
    fi
fi
UV_NO_CACHE=0
export UV_CACHE_DIR UV_NO_CACHE
if [ -n "$_pycache" ]; then
    PYTHONPYCACHEPREFIX="$_pycache"
    export PYTHONPYCACHEPREFIX
fi
if [ ! -f "$slot/uv.lock" ]; then
    "$installer_uv" lock --managed-python --project "$slot" || exit
fi
exec "$installer_uv" run --locked --no-dev --no-editable --link-mode hardlink --managed-python ${_compile_arg:+"$_compile_arg"} --project "$slot" python -I -X utf8 -B "$slot/install.py" "$@"
