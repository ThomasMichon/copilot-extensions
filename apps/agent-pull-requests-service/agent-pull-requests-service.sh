#!/bin/sh
installer_uv=uv
slot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit
unset UV_PROJECT UV_PROJECT_ENVIRONMENT UV_NO_SYNC UV_NO_PROJECT UV_WORKING_DIR UV_FROZEN PYTHONPATH PYTHONHOME VIRTUAL_ENV UV_PYTHON UV_PYTHON_PREFERENCE UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON
if [ -z "${UV_CACHE_DIR:-}" ]; then
    root=$(CDPATH= cd -- "$slot/../.." && pwd) || exit
    UV_CACHE_DIR="$root/cache/uv"
fi
if [ ! -f "$slot/uv.lock" ] || [ ! -f "$slot/.venv/pyvenv.cfg" ] || {
    [ ! -f "$slot/.venv/bin/python" ] && [ ! -f "$slot/.venv/Scripts/python.exe" ];
}; then
    printf 'Application is not staged; run the installer with --stage: %s\n' "$slot/install.sh" >&2
    exit 1
fi
if command -v cygpath >/dev/null 2>&1; then
    _slot_posix="$slot"
    slot=$(cygpath -w "$slot") || exit
    _cache_abs=$(cygpath -wa "$UV_CACHE_DIR") || exit
    UV_CACHE_DIR=$(cygpath -w "$UV_CACHE_DIR") || exit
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
fi
export UV_CACHE_DIR
exec "$installer_uv" run --locked --no-dev --no-editable --link-mode hardlink --managed-python --no-sync --no-python-downloads --project "$slot" python -I -X utf8 -B "$slot/agent-pull-requests-service.py" "$@"
