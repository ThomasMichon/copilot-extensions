#!/usr/bin/env bash
# Resolve marketplace installation context without Python, jq, or mutable state.
set -euo pipefail

if ((BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 4))); then
    case "${1:-}" in
        status|deployment-status|probe-plugin-publication|probe-legacy) ;;
        *)
            printf 'installation-context: Bash 4.4 or newer is required for installation management.\n' >&2
            exit 1
            ;;
    esac
fi

path_output_into() {
    local __installation_capture_target="$1" __installation_capture_output
    shift
    # The suffix preserves every trailing linefeed without masking failure.
    __installation_capture_output="$("$@" && printf 'x')" || return
    printf -v "$__installation_capture_target" '%s' "${__installation_capture_output%x}"
}

dirname_into() {
    local __installation_dirname_output
    path_output_into __installation_dirname_output dirname -- "$2" || return
    printf -v "$1" '%s' "${__installation_dirname_output%$'\n'}"
}

basename_into() {
    local __installation_basename_output
    path_output_into __installation_basename_output basename -- "$2" || return
    printf -v "$1" '%s' "${__installation_basename_output%$'\n'}"
}

dirname_into SCRIPT_DIR "${BASH_SOURCE[0]}"
SCRIPT_DIR="$(cd -P -- "$SCRIPT_DIR" && pwd -P && printf 'x')"
SCRIPT_DIR="${SCRIPT_DIR%x}"
SCRIPT_DIR="${SCRIPT_DIR%$'\n'}"
JSON_QUERY="$SCRIPT_DIR/json-query.awk"
JSON_ALLOW_BANNER=0
SEP=$'\034'
TEMP_FILES=()
TEMP_DIRS=()
HELD_LOCK_DIRS=()
HELD_LOCK_TOKENS=()
RUNTIME_SLOT_LOCK_TIMEOUT_SECONDS=30
RUNTIME_SLOT_COMPLETION_LOCK_TIMEOUT_SECONDS=300
MAX_SNAPSHOT_ENTRIES=100000
# Symlink-following budget for the pure-shell canonicalizer, matching the limit
# a libc path resolver applies before reporting a loop.
CANONICAL_PATH_MAX_LINK_DEPTH=40
CANONICAL_PATH_PARTS=()
MAX_SNAPSHOT_PATH_BYTES=4096
MAX_SNAPSHOT_CONTENT_BYTES=4294967296
shell_pid_into() {
    if ((BASH_VERSINFO[0] >= 4)); then
        printf -v "$1" '%s' "$BASHPID"
    else
        # exec preserves the process-substitution child's parent: the caller,
        # including when the caller is itself a command-substitution subshell.
        read -r "$1" < <(exec sh -c 'printf "%s\n" "$PPID"')
    fi
}
shell_pid_into MAIN_BASHPID
KERNEL_NAME=""
if ((BASH_VERSINFO[0] >= 4)); then
    declare -A VALIDATED_FILE_SHA256=()
    declare -A VALIDATED_FILE_IDENTITY=()
    declare -A VALIDATED_FILE_METADATA=()
else
    VALIDATED_FILE_PATHS=()
    VALIDATED_FILE_SHA256=()
    VALIDATED_FILE_IDENTITY=()
    VALIDATED_FILE_METADATA=()
fi
validated_file_key() {
    VALIDATED_FILE_KEY="$1"
    if ((BASH_VERSINFO[0] < 4)); then
        local index
        for ((index = 0; index < ${#VALIDATED_FILE_PATHS[@]}; index++)); do
            if [[ "${VALIDATED_FILE_PATHS[index]}" == "$1" ]]; then
                VALIDATED_FILE_KEY="$index"
                return
            fi
        done
        VALIDATED_FILE_KEY="${#VALIDATED_FILE_PATHS[@]}"
        VALIDATED_FILE_PATHS+=("$1")
    fi
}
SAFE_FILE_FD=""
SAFE_FILE_IDENTITY=""
SAFE_FILE_METADATA=""
CAPTURED_FILE_IDENTITY=""
CAPTURED_FILE_METADATA=""

cleanup() {
    local index path token current_pid
    shell_pid_into current_pid
    [[ "$current_pid" == "$MAIN_BASHPID" ]] || return 0
    for path in ${TEMP_FILES[@]+"${TEMP_FILES[@]}"}; do
        rm -f -- "$path" 2>/dev/null || true
    done
    for ((index = ${#TEMP_DIRS[@]} - 1; index >= 0; index--)); do
        rmdir -- "${TEMP_DIRS[index]}" 2>/dev/null || true
    done
    for ((index = ${#HELD_LOCK_DIRS[@]} - 1; index >= 0; index--)); do
        path="${HELD_LOCK_DIRS[index]}"
        token="${HELD_LOCK_TOKENS[index]}"
        if [[ -d "$path" ]]; then
            if [[ ! -e "$path/owner.json" ]]; then
                rmdir -- "$path" 2>/dev/null || true
            elif (lock_owner_matches "$path/owner.json" "$token" 2>/dev/null); then
                rm -f -- "$path/owner.json" 2>/dev/null || true
                rmdir -- "$path" 2>/dev/null || true
            fi
        fi
    done
    return 0
}
trap 'cleanup 2>/dev/null' EXIT

fail() {
    printf 'installation-context: %s\n' "$*" >&2
    exit 1
}

lowercase() {
    if ((BASH_VERSINFO[0] >= 4)); then
        printf '%s' "${1,,}"
    else
        printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]'
    fi
}

uppercase() {
    if ((BASH_VERSINFO[0] >= 4)); then
        printf '%s' "${1^^}"
    else
        printf '%s' "$1" | LC_ALL=C tr '[:lower:]' '[:upper:]'
    fi
}

matches() {
    [[ "$1" =~ $2 ]]
}

need_value() {
    (($# >= 2)) || fail "Option '$1' requires a value."
}

path_join() {
    local left="$1" right="$2"
    if [[ -z "$left" ]]; then
        printf '%s' "$right"
    else
        printf '%s%s%s' "$left" "$SEP" "$right"
    fi
}

json_query() {
    local mode="$1" file="$2" path="${3//\\/\\\\}" variable
    if [[ "$file" == @* ]]; then
        variable="${file#@}"
        LC_ALL=C awk -f "$JSON_QUERY" -v "mode=$mode" -v "query_path=$path" -v "allow_banner=${JSON_ALLOW_BANNER:-0}" - <<<"${!variable-}"
        return
    fi
    LC_ALL=C awk -f "$JSON_QUERY" -v "mode=$mode" -v "query_path=$path" -v "allow_banner=${JSON_ALLOW_BANNER:-0}" "$file"
}

json_source_label() {
    case "$1" in
        @SOURCE_JSON) printf -- '--source-json' ;;
        @LEGACY_PROBE_JSON) printf -- '--legacy-probe-json' ;;
        @*) printf 'inline JSON' ;;
        *) printf '%s' "$1" ;;
    esac
}

json_try_query() {
    local target="$1" mode="$2" file="$3" path="$4" output status
    set +e
    output="$(json_query "$mode" "$file" "$path")"
    status=$?
    set -e
    printf -v "$target" '%s' "$output"
    return "$status"
}

json_object_keys_query() {
    json_query keys "$1" "$2"
}

json_object_keys() {
    local file="$1" path="$2" raw status
    set +e
    raw="$(json_object_keys_query "$file" "$path")"
    status=$?
    set -e
    case "$status" in
        0) ;;
        2) fail "Invalid JSON in '$(json_source_label "$file")'." ;;
        3) fail "Missing JSON object in '$(json_source_label "$file")'." ;;
        4) fail "Expected a JSON object in '$(json_source_label "$file")'." ;;
        5) fail "JSON property must use exact case in '$(json_source_label "$file")'." ;;
        *) fail "Cannot read JSON object keys in '$(json_source_label "$file")'." ;;
    esac
    printf '%s\n' "$raw"
}

json_optional_into() {
    local target="$1" file="$2" path="$3" default_value="${4-}" encoded status escapes="" decoded=""
    if json_try_query encoded hex "$file" "$path"; then
        status=0
    else
        status=$?
    fi
    case "$status" in
        0)
            while [[ -n "$encoded" ]]; do
                [[ "${encoded:0:2}" != 00 ]] ||
                    fail "JSON strings containing NUL are unsupported."
                escapes+="\\x${encoded:0:2}"
                encoded="${encoded:2}"
            done
            printf -v decoded '%b' "$escapes"
            printf -v "$target" '%s' "$decoded"
            ;;
        3) printf -v "$target" '%s' "$default_value" ;;
        2) fail "Invalid JSON in '$(json_source_label "$file")'." ;;
        4) fail "Expected a scalar JSON value in '$(json_source_label "$file")'." ;;
        5) fail "JSON property must use exact case in '$(json_source_label "$file")'." ;;
        *) fail "Cannot read JSON value in '$(json_source_label "$file")'." ;;
    esac
}

json_optional_path() {
    local result
    json_optional_into result "$1" "$2" "${3-}"
    printf '%s' "$result"
}

json_optional_string_into() {
    local target="$1" file="$2" path="$3" default_value="${4-}" type
    type="$(json_optional_type_path "$file" "$path")"
    case "$type" in
        "")
            printf -v "$target" '%s' "$default_value"
            ;;
        null)
            printf -v "$target" '%s' "$default_value"
            ;;
        string)
            json_optional_into "$target" "$file" "$path" "$default_value"
            ;;
        *)
            fail "Source field '${path##*"$SEP"}' must be a string."
            ;;
    esac
}

json_type_path() {
    local file="$1" path="$2" result status
    if json_try_query result type "$file" "$path"; then
        status=0
    else
        status=$?
    fi
    case "$status" in
        0) printf '%s' "$result" ;;
        3) ;;
        2) fail "Invalid JSON in '$(json_source_label "$file")'." ;;
        5) fail "JSON property must use exact case in '$(json_source_label "$file")'." ;;
        *) fail "Cannot read JSON type in '$(json_source_label "$file")'." ;;
    esac
    return 0
}

json_optional_type_path() {
    local file="$1" path="$2" result status
    if json_try_query result type "$file" "$path"; then
        status=0
    else
        status=$?
    fi
    case "$status" in
        0) printf '%s' "$result" ;;
        3) ;;
        2) fail "Invalid JSON in '$(json_source_label "$file")'." ;;
        5) fail "JSON property must use exact case in '$(json_source_label "$file")'." ;;
        *) fail "Cannot read JSON type in '$(json_source_label "$file")'." ;;
    esac
    return 0
}

json_length_path() {
    local file="$1" path="$2" result status
    if json_try_query result len "$file" "$path"; then
        status=0
    else
        status=$?
    fi
    case "$status" in
        0) printf '%s' "$result" ;;
        2) fail "Invalid JSON in '$(json_source_label "$file")'." ;;
        3) fail "Missing JSON array or object in '$(json_source_label "$file")'." ;;
        4) fail "Expected a JSON array or object in '$(json_source_label "$file")'." ;;
        5) fail "JSON property must use exact case in '$(json_source_label "$file")'." ;;
        *) fail "Cannot read JSON length in '$(json_source_label "$file")'." ;;
    esac
}

assert_json_type() {
    local file="$1" path="$2" expected="$3" label="$4"
    [[ "$(json_type_path "$file" "$path")" == "$expected" ]] ||
        fail "$label must be a JSON $expected."
}

json_quote() {
    JSON_VALUE="$1" LC_ALL=C awk '
        BEGIN {
            value = ENVIRON["JSON_VALUE"]
            printf "\""
            for (index_value = 1; index_value <= length(value); index_value++) {
                character = substr(value, index_value, 1)
                code = 0
                for (candidate = 1; candidate < 256; candidate++) {
                    if (sprintf("%c", candidate) == character) {
                        code = candidate
                        break
                    }
                }
                if (character == "\"") printf "\\\""
                else if (character == "\\") printf "\\\\"
                else if (character == "\b") printf "\\b"
                else if (character == "\f") printf "\\f"
                else if (character == "\n") printf "\\n"
                else if (character == "\r") printf "\\r"
                else if (character == "\t") printf "\\t"
                else if (code > 0 && code < 32) printf "\\u%04x", code
                else printf "%s", character
            }
            printf "\""
        }
    '
}

utc_now() {
    date -u '+%Y-%m-%dT%H:%M:%SZ'
}

random_token() {
    local token=""
    if [[ -r /dev/urandom ]]; then
        token="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')"
    fi
    [[ "$token" =~ ^[0-9a-f]{32}$ ]] ||
        token="$(printf '%08x%08x%08x%08x' "$$" "${PPID:-0}" "${RANDOM:-0}" "${RANDOM:-0}")"
    printf '%s' "${token:0:32}"
}

atomic_write_json() {
    local path="$1" content="$2" skip_lock="${3:-false}" directory temporary name
    dirname_into directory "$path" || return
    mkdir -p -- "$directory"
    basename_into name "$path" || return
    path_output_into temporary mktemp "$directory/.$name.tmp.XXXXXX" || return
    temporary="${temporary%$'\n'}"
    TEMP_FILES+=("$temporary")
    printf '%s\n' "$content" >"$temporary"
    if ((${#HELD_LOCK_DIRS[@]} > 0)) && [[ "$skip_lock" != true ]]; then
        assert_all_locks_owned
    fi
    mv -f -- "$temporary" "$path"
    unset 'VALIDATED_FILE_SHA256[$path]'
    unset 'VALIDATED_FILE_IDENTITY[$path]'
    unset 'VALIDATED_FILE_METADATA[$path]'
}

atomic_write_text() {
    local path="$1" content="$2" directory temporary name
    dirname_into directory "$path" || return
    mkdir -p -- "$directory"
    basename_into name "$path" || return
    path_output_into temporary mktemp "$directory/.$name.tmp.XXXXXX" || return
    temporary="${temporary%$'\n'}"
    TEMP_FILES+=("$temporary")
    printf '%s\n' "$content" >"$temporary"
    if ((${#HELD_LOCK_DIRS[@]} > 0)); then
        assert_all_locks_owned
    fi
    [[ ! -d "$path" || -L "$path" ]] ||
        fail "Cannot atomically replace text marker because the destination is a directory: '$path'."
    mv -f -- "$temporary" "$path"
    unset 'VALIDATED_FILE_SHA256[$path]'
    unset 'VALIDATED_FILE_IDENTITY[$path]'
    unset 'VALIDATED_FILE_METADATA[$path]'
}

lock_owner_matches() {
    local owner="$1" expected_token="$2" token
    [[ -f "$owner" ]] || return 1
    json_optional_string_into token "$owner" token
    [[ "$token" == "$expected_token" ]]
}

assert_lock_owned() {
    local index path token
    index=$((${#HELD_LOCK_DIRS[@]} - 1))
    ((index >= 0)) || fail "Installation lock is not held."
    path="${HELD_LOCK_DIRS[index]}"
    token="${HELD_LOCK_TOKENS[index]}"
    [[ -d "$path" ]] ||
        fail "Installation lock is not held."
    lock_owner_matches "$path/owner.json" "$token" ||
        fail "Installation lock '$path' ownership changed during mutation."
}

assert_all_locks_owned() {
    local index path token
    ((${#HELD_LOCK_DIRS[@]} > 0)) || fail "Installation lock is not held."
    for ((index = 0; index < ${#HELD_LOCK_DIRS[@]}; index++)); do
        path="${HELD_LOCK_DIRS[index]}"
        token="${HELD_LOCK_TOKENS[index]}"
        [[ -d "$path" ]] ||
            fail "Installation lock '$path' is not held."
        lock_owner_matches "$path/owner.json" "$token" ||
            fail "Installation lock '$path' ownership changed during mutation."
    done
}

acquire_lock() {
    local path="$1" kind="$2" marketplace_id="$3" plugin_id="${4-}"
    local timeout_seconds="${5:-5}"
    local deadline owner owner_snapshot owner_host owner_pid host token owner_schema owner_version
    local owner_kind owner_marketplace owner_plugin owner_token directory
    host="$(hostname)"
    host="${host%%.*}"
    host="$(lowercase "$host")"
    token="$(random_token)"
    dirname_into directory "$path" || return
    mkdir -p -- "$directory"
    deadline=$((SECONDS + timeout_seconds))
    while ((SECONDS < deadline)); do
        if mkdir -- "$path" 2>/dev/null; then
            HELD_LOCK_DIRS+=("$path")
            HELD_LOCK_TOKENS+=("$token")
            owner="$path/owner.json"
            atomic_write_json "$owner" "{
  \"schema\":\"copilot-extensions.installation-lock\",
  \"version\":1,
  \"kind\":$(json_quote "$kind"),
  \"marketplaceId\":$(json_quote "$marketplace_id"),
  \"pluginId\":$(json_quote "$plugin_id"),
  \"token\":$(json_quote "$token"),
  \"host\":$(json_quote "$host"),
  \"pid\":$$,
  \"acquiredAt\":$(json_quote "$(utc_now)")
}" true
            return
        fi
        owner="$path/owner.json"
        if [[ ! -f "$owner" ]]; then
            sleep 0.01
            continue
        fi
        owner_snapshot="$(mktemp "${TMPDIR:-/tmp}/installation-context-lock.XXXXXX")"
        TEMP_FILES+=("$owner_snapshot")
        if ! cp -- "$owner" "$owner_snapshot" 2>/dev/null; then
            sleep 0.01
            continue
        fi
        json_optional_string_into owner_schema "$owner_snapshot" schema
        owner_version="$(json_optional_path "$owner_snapshot" version)"
        json_optional_string_into owner_kind "$owner_snapshot" kind
        json_optional_string_into owner_marketplace "$owner_snapshot" marketplaceId
        json_optional_string_into owner_plugin "$owner_snapshot" pluginId
        json_optional_string_into owner_token "$owner_snapshot" token
        json_optional_string_into owner_host "$owner_snapshot" host
        owner_pid="$(json_optional_path "$owner_snapshot" pid)"
        [[ "$owner_schema" == copilot-extensions.installation-lock &&
           "$owner_version" == 1 &&
           "$owner_kind" == "$kind" &&
           "$owner_marketplace" == "$marketplace_id" &&
           "$owner_plugin" == "$plugin_id" &&
           -n "$owner_token" ]] ||
            fail "Installation lock owner receipt '$owner' is invalid."
        assert_json_type "$owner_snapshot" version number "installation lock version in '$owner'"
        assert_json_type "$owner_snapshot" pid number "installation lock pid in '$owner'"
        [[ "$owner_pid" =~ ^[1-9][0-9]*$ ]] ||
            fail "Installation lock owner receipt '$owner' is invalid."
        if [[ "$owner_host" == "$host" ]]; then
            if ! kill -0 "$owner_pid" 2>/dev/null && [[ ! -d "/proc/$owner_pid" ]]; then
                sleep 0.01
                if [[ ! -d "$path" ]] ||
                    ! lock_owner_matches "$owner" "$owner_token"; then
                    continue
                fi
                fail "Installation lock '$path' has a stale owner (host=$owner_host, pid=$owner_pid); explicit repair is required."
            fi
            sleep 0.01
            continue
        fi
        fail "Installation lock '$path' is busy (host=$owner_host, pid=$owner_pid)."
    done
    if [[ ! -f "$path/owner.json" ]]; then
        local modified now
        if modified="$(stat -c %Y -- "$path" 2>/dev/null)"; then
            now="$(date +%s)"
            if ((now - modified >= 5)); then
                fail "Installation lock '$path' has no owner receipt; explicit repair is required."
            fi
        fi
        fail "Installation lock '$path' remained busy."
    fi
    fail "Installation lock '$path' remained busy."
}

release_lock() {
    local index path
    assert_lock_owned
    index=$((${#HELD_LOCK_DIRS[@]} - 1))
    path="${HELD_LOCK_DIRS[index]}"
    rm -f -- "$path/owner.json"
    rmdir -- "$path" ||
        fail "Cannot release installation lock '$path'."
    unset 'HELD_LOCK_DIRS[index]'
    unset 'HELD_LOCK_TOKENS[index]'
    HELD_LOCK_DIRS=(${HELD_LOCK_DIRS[@]+"${HELD_LOCK_DIRS[@]}"})
    HELD_LOCK_TOKENS=(${HELD_LOCK_TOKENS[@]+"${HELD_LOCK_TOKENS[@]}"})
}

is_absolute() {
    [[ "$1" == /* ]]
}

# Split a path into components on '/' with pathname expansion disabled, so a
# component containing a glob metacharacter survives verbatim. Results are
# appended to the CANONICAL_PATH_PARTS array.
canonical_split_path() {
    local value="$1" glob_was_disabled=0 part
    if [[ "$-" == *f* ]]; then
        glob_was_disabled=1
    fi
    set -f
    local IFS=/
    for part in $value; do
        CANONICAL_PATH_PARTS+=("$part")
    done
    if ((glob_was_disabled == 0)); then
        set +f
    fi
}

# Canonicalize a path whose leaf does not exist yet, reproducing GNU
# `realpath -m` on a BSD userland where `realpath` has no `-m` and
# `readlink -f` refuses a missing leaf.
#
# Components are resolved incrementally, exactly as `realpath -m` does: '..'
# pops the already-resolved prefix, and any component that is a symlink is
# followed even when its target does not exist yet. Resolving one component at
# a time is what makes this safe -- resolving a prefix once and then appending
# the remainder lexically misses a symlink that only becomes reachable after a
# '..' pops back to it, which lets a containment check accept a path that later
# traverses somewhere else entirely.
canonical_missing_path() {
    local value="$1" out="" part target link_depth=0 index=0
    local -a pending=()
    [[ "$value" == /* ]] || value="$PWD/$value"
    CANONICAL_PATH_PARTS=()
    canonical_split_path "$value"
    pending=(${CANONICAL_PATH_PARTS[@]+"${CANONICAL_PATH_PARTS[@]}"})
    while ((index < ${#pending[@]})); do
        part="${pending[index]}"
        index=$((index + 1))
        case "$part" in
            "" | ".")
                continue
                ;;
            "..")
                out="${out%/*}"
                continue
                ;;
        esac
        # A symlink is followed whether or not its target exists, which is what
        # keeps this in step with `realpath -m` and the Python adapter.
        if [[ -L "$out/$part" ]]; then
            link_depth=$((link_depth + 1))
            if ((link_depth > CANONICAL_PATH_MAX_LINK_DEPTH)); then
                fail "Too many levels of symbolic links: $value"
            fi
            # Existing targets can be fully resolved in one call.
            if command -v realpath >/dev/null 2>&1 &&
                target="$(realpath "$out/$part" 2>/dev/null && printf 'x')"; then
                target="${target%x}"
                out="${target%$'\n'}"
                continue
            fi
            command -v readlink >/dev/null 2>&1 ||
                fail "Cannot resolve path: $value"
            # Both GNU and BSD support -n; avoid their differing newline rules.
            path_output_into target readlink -n "$out/$part" 2>/dev/null ||
                fail "Cannot resolve path: $value"
            CANONICAL_PATH_PARTS=()
            canonical_split_path "$target"
            if [[ "$target" == /* ]]; then
                out=""
            fi
            pending=(
                ${CANONICAL_PATH_PARTS[@]+"${CANONICAL_PATH_PARTS[@]}"}
                "${pending[@]:index}"
            )
            index=0
            continue
        fi
        out="$out/$part"
    done
    printf '%s' "${out:-/}"
}

canonical_path_into() {
    local __installation_canonical_target="$1"
    shift
    path_output_into "$__installation_canonical_target" canonical_path "$@"
}

_is_win_shell() { [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* || "${OSTYPE:-}" == win32* ]]; }
_win_path_into() {
    local t="$1" v="$2" c=""
    if _is_win_shell; then
        [[ "$v" =~ ^\\\\\?\\[Uu][Nn][Cc]\\(.*)$ ]] && v="\\\\${BASH_REMATCH[1]}"
        [[ "$v" =~ ^\\\\\?\\([A-Za-z]:[\\/].*)$ ]] && v="${BASH_REMATCH[1]}"
        if [[ "$v" =~ ^([A-Za-z]):([/\\].*)$ ]]; then
            command -v cygpath >/dev/null 2>&1 && c="$(cygpath -u -- "$v" 2>/dev/null)" && [[ -n "$c" ]] && { printf -v "$t" '%s' "$c"; return 0; }
            printf -v "$t" '/%s%s' "$(lowercase "${BASH_REMATCH[1]}")" "${BASH_REMATCH[2]//\\//}"; return 0
        elif [[ "$v" =~ ^\\\\([^\\/]+\\.+)$ ]]; then printf -v "$t" '//%s' "${BASH_REMATCH[1]//\\//}"; return 0; fi
    fi; printf -v "$t" '%s' "$v"
}
_win_native_into() {
    local t="$1" v="$2" c=""
    if _is_win_shell; then
        command -v cygpath >/dev/null 2>&1 && c="$(cygpath -w -- "$v" 2>/dev/null)" && [[ -n "$c" ]] && { printf -v "$t" '%s' "$c"; return 0; }
        [[ "$v" =~ ^//(.+)$ ]] && { printf -v "$t" '\\\\%s' "${BASH_REMATCH[1]//\//\\}"; return 0; }
        [[ "$v" =~ ^/([A-Za-z])(/.*)?$ ]] && { local r="${BASH_REMATCH[2]:-/}"; printf -v "$t" '%s:%s' "${BASH_REMATCH[1]^}" "${r//\//\\}"; return 0; }
    fi; printf -v "$t" '%s' "$v"
}

canonical_path() {
    local value="$1" must_exist="${2:-false}" result have_tool=false
    [[ -n "${value//[[:space:]]/}" ]] || fail "A required path is empty."
    value="${value/#\~/$HOME}"
    _win_path_into value "$value"
    if [[ "$must_exist" == true && ! -e "$value" ]]; then
        fail "Path does not exist: $value"
    fi
    if command -v realpath >/dev/null 2>&1; then
        have_tool=true
        if path_output_into result realpath -m -- "$value" 2>/dev/null; then
            printf '%s' "${result%$'\n'}"
            return
        fi
    fi
    if command -v readlink >/dev/null 2>&1; then
        have_tool=true
        if path_output_into result readlink -fn -- "$value" 2>/dev/null; then
            printf '%s' "$result"
            return
        fi
    fi
    [[ "$have_tool" == true ]] ||
        fail "Cannot canonicalize paths: realpath or readlink is required."
    canonical_missing_path "$value"
}

paths_equal() {
    local left right
    canonical_path_into left "$1" || return
    canonical_path_into right "$2" || return
    if _is_win_shell; then [[ "$(lowercase "$left")" == "$(lowercase "$right")" ]]; else [[ "$left" == "$right" ]]; fi
}

parent_paths_equal() {
    local __installation_parent
    dirname_into __installation_parent "$1" || return
    paths_equal "$__installation_parent" "$2"
}

path_is_within() {
    local child parent
    canonical_path_into child "$1" || return
    canonical_path_into parent "$2" || return
    if _is_win_shell; then child="$(lowercase "$child")"; parent="$(lowercase "$parent")"; fi
    [[ "$child" == "$parent" || "$child" == "$parent/"* ]]
}

utf8_length() {
    LC_ALL=C printf '%s' "$1" | wc -c | tr -d '[:space:]'
}

digest_record() {
    local record="$1" digest
    if command -v sha256sum >/dev/null 2>&1; then
        digest="$(printf '%s' "$record" | sha256sum | awk '{print $1}')"
    elif command -v shasum >/dev/null 2>&1; then
        digest="$(printf '%s' "$record" | shasum -a 256 | awk '{print $1}')"
    elif command -v openssl >/dev/null 2>&1; then
        digest="$(printf '%s' "$record" | openssl dgst -sha256 | awk '{print $NF}')"
    else
        fail "No SHA-256 implementation is available (sha256sum, shasum, or openssl)."
    fi
    [[ "$digest" =~ ^[0-9a-fA-F]{64}$ ]] || fail "SHA-256 implementation returned an invalid digest."
    lowercase "$digest"
}

ensure_kernel_name() {
    if [[ -z "$KERNEL_NAME" ]]; then
        command -v uname >/dev/null 2>&1 ||
            fail "Cannot identify the platform for safe file validation."
        KERNEL_NAME="$(uname -s)" ||
            fail "Cannot identify the platform for safe file validation."
    fi
}

stat_file_metadata() {
    local path="$1" follow="${2:-false}" result
    ensure_kernel_name
    if [[ "$KERNEL_NAME" == Darwin ]]; then
        if [[ "$follow" == true && "$path" =~ ^/dev/fd/([0-9]+)$ ]]; then
            # fdescfs path identity can differ from the opened file's identity.
            stat -f '%HT|%d|%i|%z|%m|%c' <&"${BASH_REMATCH[1]}" 2>/dev/null
        elif [[ "$follow" == true ]]; then
            stat -L -f '%HT|%d|%i|%z|%m|%c' "$path" 2>/dev/null
        else
            stat -f '%HT|%d|%i|%z|%m|%c' "$path" 2>/dev/null
        fi
        return
    fi
    local arguments=(-c '%F|%d|%i|%s|%y|%z')
    if [[ "$follow" == true ]]; then
        arguments=(-L ${arguments[@]+"${arguments[@]}"})
    fi
    stat ${arguments[@]+"${arguments[@]}"} -- "$path" 2>/dev/null
}

utf8_is_well_formed() {
    LC_ALL=C printf '%s' "$1" |
        od -An -v -tu1 |
        LC_ALL=C awk '
            BEGIN {
                remaining = 0
                minimum = 128
                maximum = 191
                valid = 1
            }
            {
                for (field = 1; field <= NF; field++) {
                    byte = $field + 0
                    if (remaining > 0) {
                        if (byte < minimum || byte > maximum) {
                            valid = 0
                            exit
                        }
                        remaining--
                        minimum = 128
                        maximum = 191
                        continue
                    }
                    if (byte <= 127) {
                        continue
                    }
                    if (byte >= 194 && byte <= 223) {
                        remaining = 1
                        continue
                    }
                    if (byte == 224) {
                        remaining = 2
                        minimum = 160
                        continue
                    }
                    if ((byte >= 225 && byte <= 236) ||
                        (byte >= 238 && byte <= 239)) {
                        remaining = 2
                        continue
                    }
                    if (byte == 237) {
                        remaining = 2
                        maximum = 159
                        continue
                    }
                    if (byte == 240) {
                        remaining = 3
                        minimum = 144
                        continue
                    }
                    if (byte >= 241 && byte <= 243) {
                        remaining = 3
                        continue
                    }
                    if (byte == 244) {
                        remaining = 3
                        maximum = 143
                        continue
                    }
                    valid = 0
                    exit
                }
            }
            END {
                if (!valid || remaining != 0) {
                    exit 1
                }
            }
        '
}

metadata_is_regular() {
    local kind="${1%%|*}"
    [[ "$kind" == "regular file" ||
       "$kind" == "regular empty file" ||
       "$kind" == "Regular File" ]]
}

metadata_is_directory() {
    local kind="${1%%|*}"
    [[ "$kind" == "directory" || "$kind" == "Directory" ]]
}

metadata_size() {
    local metadata="$1" remainder
    remainder="${metadata#*|}"
    remainder="${remainder#*|}"
    remainder="${remainder#*|}"
    printf '%s' "${remainder%%|*}"
}

metadata_identity() {
    local metadata="$1" remainder device inode
    remainder="${metadata#*|}"
    device="${remainder%%|*}"
    remainder="${remainder#*|}"
    inode="${remainder%%|*}"
    printf '%s:%s' "$device" "$inode"
}

open_input_fd() {
    if ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 1))); then
        exec {SAFE_OPEN_FD}<"$1"
    else
        # The helper owns one input descriptor at a time. Reserve a descriptor
        # supported by stock macOS Bash rather than requiring dynamic FDs.
        exec 9<"$1" || return
        SAFE_OPEN_FD=9
    fi
}

close_input_fd() {
    local fd="$1"
    if ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 1))); then
        exec {fd}<&-
    else
        exec 9<&-
    fi
}

open_regular_file_once() {
    local path="$1" label="$2" require_same_identity="${3:-false}"
    local guard_blocking_open="${4:-true}"
    local current current_identity opened opened_identity descriptor_path fd attempt
    local open_watchdog="" open_parent_pid="" open_status=0

    [[ -e "$path" ]] || fail "$label must exist."
    for ((attempt = 0; attempt < 64; attempt++)); do
        [[ -e "$path" ]] || continue
        [[ ! -L "$path" ]] ||
            fail "$label may not be a symbolic link or reparse point."
        if [[ "$guard_blocking_open" == true ]]; then
            trap 'trap - USR1; return 97' USR1
            shell_pid_into open_parent_pid
            (
                local open_timer="" open_timer_status
                trap 'if [[ -n "$open_timer" ]]; then kill "$open_timer" 2>/dev/null || true; wait "$open_timer" 2>/dev/null || true; fi' EXIT
                trap 'exit 0' TERM INT
                sleep 2 &
                open_timer=$!
                wait "$open_timer" && open_timer_status=0 || open_timer_status=$?
                open_timer=""
                ((open_timer_status == 0)) || exit "$open_timer_status"
                kill -USR1 "$open_parent_pid" 2>/dev/null || true
            ) </dev/null >/dev/null 2>&1 &
            open_watchdog=$!
        fi
        open_input_fd "$path" && open_status=0 || open_status=$?
        if ((open_status != 0)); then
            if [[ -n "$open_watchdog" ]]; then
                kill "$open_watchdog" 2>/dev/null || true
                wait "$open_watchdog" 2>/dev/null || true
                trap - USR1
                open_watchdog=""
            fi
            ((open_status != 97)) || return 97
            continue
        fi
        fd="$SAFE_OPEN_FD"
        if [[ -n "$open_watchdog" ]]; then
            kill "$open_watchdog" 2>/dev/null || true
            wait "$open_watchdog" 2>/dev/null || true
            trap - USR1
            open_watchdog=""
        fi
        shell_pid_into open_parent_pid
        descriptor_path="/proc/$open_parent_pid/fd/$fd"
        if [[ ! -e "$descriptor_path" ]]; then
            descriptor_path="/dev/fd/$fd"
        fi
        opened="$(stat_file_metadata "$descriptor_path" true)" || {
            close_input_fd "$fd"
            fail "Cannot inspect opened $(lowercase "$label") '$path'."
        }
        if ! metadata_is_regular "$opened"; then
            close_input_fd "$fd"
            fail "$label must be an ordinary file."
        fi
        [[ ! -L "$path" ]] || {
            close_input_fd "$fd"
            fail "$label may not be a symbolic link or reparse point."
        }
        current="$(stat_file_metadata "$path")" || {
            close_input_fd "$fd"
            continue
        }
        metadata_is_regular "$current" || {
            close_input_fd "$fd"
            fail "$label must be an ordinary file."
        }
        current_identity="$(metadata_identity "$current")"
        opened_identity="$(metadata_identity "$opened")"
        if [[ "$current_identity" == "$opened_identity" ]]; then
            SAFE_FILE_FD="$fd"
            SAFE_FILE_IDENTITY="$opened_identity"
            SAFE_FILE_METADATA="$opened"
            return
        fi
        if [[ "$require_same_identity" != true && "$attempt" -eq 63 ]]; then
            SAFE_FILE_FD="$fd"
            SAFE_FILE_IDENTITY="$opened_identity"
            SAFE_FILE_METADATA="$opened"
            return
        fi
        close_input_fd "$fd"
    done
    fail "$label changed while it was being opened."
}

finish_regular_file_once() {
    local path="$1" label="$2" require_same_identity="${3:-false}"
    local descriptor_path opened_after current current_pid

    shell_pid_into current_pid
    descriptor_path="/proc/$current_pid/fd/$SAFE_FILE_FD"
    if [[ ! -e "$descriptor_path" ]]; then
        descriptor_path="/dev/fd/$SAFE_FILE_FD"
    fi
    opened_after="$(stat_file_metadata "$descriptor_path" true)" || {
        close_input_fd "$SAFE_FILE_FD"
        fail "Cannot inspect opened $(lowercase "$label") '$path'."
    }
    close_input_fd "$SAFE_FILE_FD"
    [[ ! -L "$path" ]] ||
        fail "$label may not be a symbolic link or reparse point."
    current="$(stat_file_metadata "$path")" ||
        fail "Cannot inspect $(lowercase "$label") '$path'."
    metadata_is_regular "$current" || fail "$label must be an ordinary file."
    if [[ "$require_same_identity" == true ]]; then
        [[ "$(metadata_identity "$opened_after")" == "$SAFE_FILE_IDENTITY" &&
           "$opened_after" == "$SAFE_FILE_METADATA" &&
           "$(metadata_identity "$current")" == "$SAFE_FILE_IDENTITY" &&
           "$current" == "$SAFE_FILE_METADATA" ]] ||
            fail "$label changed while it was being read."
    fi
    SAFE_FILE_FD=""
    SAFE_FILE_IDENTITY=""
    SAFE_FILE_METADATA=""
}

capture_regular_file() {
    local path="$1" label="$2" destination="$3" require_same_identity="${4:-false}"
    local guard_blocking_open="${5:-true}"
    open_regular_file_once \
        "$path" "$label" "$require_same_identity" "$guard_blocking_open" ||
        fail "$label could not be opened safely without blocking."
    CAPTURED_FILE_IDENTITY="$SAFE_FILE_IDENTITY"
    CAPTURED_FILE_METADATA="$SAFE_FILE_METADATA"
    cat <&"$SAFE_FILE_FD" >"$destination" ||
        fail "Cannot capture $(lowercase "$label") '$path'."
    finish_regular_file_once "$path" "$label" "$require_same_identity"
}

capture_json_for_validation() {
    local target="$1" path="$2" label="$3" capture digest cache_key
    capture="$(mktemp "${TMPDIR:-/tmp}/installation-context-read.XXXXXX")" ||
        fail "Cannot capture $(lowercase "$label")."
    TEMP_FILES+=("$capture")
    capture_regular_file "$path" "$label" "$capture" true
    digest="$(digest_file "$capture")"
    validated_file_key "$path"
    cache_key="$VALIDATED_FILE_KEY"
    if [[ -n "${VALIDATED_FILE_SHA256[$cache_key]-}" &&
          ("${VALIDATED_FILE_SHA256[$cache_key]}" != "$digest" ||
           "${VALIDATED_FILE_IDENTITY[$cache_key]}" != "$CAPTURED_FILE_IDENTITY" ||
           "${VALIDATED_FILE_METADATA[$cache_key]}" != "$CAPTURED_FILE_METADATA") ]]; then
        fail "File '$path' changed after it was validated."
    fi
    VALIDATED_FILE_SHA256["$cache_key"]="$digest"
    VALIDATED_FILE_IDENTITY["$cache_key"]="$CAPTURED_FILE_IDENTITY"
    VALIDATED_FILE_METADATA["$cache_key"]="$CAPTURED_FILE_METADATA"
    printf -v "$target" '%s' "$capture"
}

digest_safe_file_fd_into() {
    local target="$1" value
    if command -v sha256sum >/dev/null 2>&1; then
        value="$(sha256sum <&"$SAFE_FILE_FD" | awk '{print $1}')" ||
            fail "Cannot hash the opened file."
    elif command -v shasum >/dev/null 2>&1; then
        value="$(shasum -a 256 <&"$SAFE_FILE_FD" | awk '{print $1}')" ||
            fail "Cannot hash the opened file."
    elif command -v openssl >/dev/null 2>&1; then
        value="$(openssl dgst -sha256 <&"$SAFE_FILE_FD" | awk '{print $NF}')" ||
            fail "Cannot hash the opened file."
    else
        fail "No SHA-256 implementation is available (sha256sum, shasum, or openssl)."
    fi
    [[ "$value" =~ ^[0-9a-fA-F]{64}$ ]] ||
        fail "SHA-256 output is invalid."
    printf -v "$target" '%s' "$(lowercase "$value")"
}

digest_file() {
    local path="$1" digest current_identity opened_identity opened_metadata
    local verification_digest verification_identity verification_metadata cache_key
    validated_file_key "$path"
    cache_key="$VALIDATED_FILE_KEY"
    if [[ -n "${VALIDATED_FILE_SHA256[$cache_key]-}" ]]; then
        open_regular_file_once "$path" "File '$path'" true
        current_identity="$SAFE_FILE_IDENTITY"
        opened_metadata="$SAFE_FILE_METADATA"
        digest_safe_file_fd_into digest
        finish_regular_file_once "$path" "File '$path'" true
        [[ "$current_identity" == "${VALIDATED_FILE_IDENTITY[$cache_key]}" &&
           "$opened_metadata" == "${VALIDATED_FILE_METADATA[$cache_key]}" &&
           "$digest" == "${VALIDATED_FILE_SHA256[$cache_key]}" ]] ||
            fail "File '$path' changed after it was validated."
        printf '%s' "$digest"
        return
    fi
    open_regular_file_once "$path" "File '$path'" true
    opened_identity="$SAFE_FILE_IDENTITY"
    opened_metadata="$SAFE_FILE_METADATA"
    digest_safe_file_fd_into digest
    finish_regular_file_once "$path" "File '$path'" true
    ensure_kernel_name
    if [[ "$KERNEL_NAME" == Darwin ]]; then
        open_regular_file_once "$path" "File '$path'" true
        verification_identity="$SAFE_FILE_IDENTITY"
        verification_metadata="$SAFE_FILE_METADATA"
        digest_safe_file_fd_into verification_digest
        finish_regular_file_once "$path" "File '$path'" true
        [[ "$verification_identity" == "$opened_identity" &&
           "$verification_metadata" == "$opened_metadata" &&
           "$verification_digest" == "$digest" ]] ||
            fail "File '$path' changed while it was being hashed."
    fi
    VALIDATED_FILE_SHA256["$cache_key"]="$digest"
    VALIDATED_FILE_IDENTITY["$cache_key"]="$opened_identity"
    VALIDATED_FILE_METADATA["$cache_key"]="$opened_metadata"
    printf '%s' "$digest"
}

hex_utf8() {
    LC_ALL=C printf '%s' "$1" | od -An -v -tx1 | tr -d ' \n'
}

decode_hex_into() {
    local target="$1" encoded="$2" escapes="" byte
    while [[ -n "$encoded" ]]; do
        byte="${encoded:0:2}"
        escapes+="\\x$byte"
        encoded="${encoded:2}"
    done
    printf -v "$target" '%b' "$escapes"
}

snapshot_tree_index() {
    local root="$1" index_path="$2" state_path="$3"
    local max_entries="$4" max_path_bytes="$5" max_content_bytes="$6"
    local unsorted_index unsorted_state find_fd find_pid path relative encoded
    local metadata kind size root_metadata canonical_entry entry_count=0 total_content_bytes=0
    local LC_ALL=C
    command -v sort >/dev/null 2>&1 ||
        fail "Cannot sort snapshot contents because the sort utility is unavailable."
    unsorted_index="$(mktemp "${TMPDIR:-/tmp}/installation-context-index.XXXXXX")" ||
        fail "Cannot stage the snapshot content index."
    unsorted_state="$(mktemp "${TMPDIR:-/tmp}/installation-context-state.XXXXXX")" ||
        fail "Cannot stage the snapshot tree state."
    TEMP_FILES+=("$unsorted_index" "$unsorted_state" "$index_path" "$state_path")
    root_metadata="$(stat_file_metadata "$root")" ||
        fail "Cannot inspect snapshot root '$root'."
    metadata_is_directory "$root_metadata" ||
        fail "Snapshot root must be an ordinary directory."
    [[ ! -L "$root" ]] ||
        fail "Snapshot root may not traverse a symbolic link or reparse point."
    printf 'R\t\t%s\n' "$root_metadata" >"$unsorted_state"
    exec {find_fd}< <(find "$root" -mindepth 1 -print0)
    find_pid=$!
    while IFS= read -r -d '' path <&"$find_fd"; do
        entry_count=$((entry_count + 1))
        ((entry_count <= max_entries)) ||
            fail "Snapshot content exceeds the $max_entries-entry limit."
        relative="${path#"$root"/}"
        utf8_is_well_formed "$relative" ||
            fail "Snapshot content path is not valid UTF-8."
        ((${#relative} <= max_path_bytes)) ||
            fail "Snapshot content relative path exceeds the $max_path_bytes-byte UTF-8 limit: '$relative'."
        [[ ! -L "$path" ]] ||
            fail "Snapshot content may not contain symbolic links or reparse points: '$relative'."
        metadata="$(stat_file_metadata "$path")" ||
            fail "Cannot inspect snapshot content '$relative'."
        encoded="$(hex_utf8 "$relative")"
        if metadata_is_directory "$metadata"; then
            kind=D
            canonical_path_into canonical_entry "$path" true || return
            paths_equal "$canonical_entry" "$path" ||
                fail "Snapshot content may not traverse symbolic links or reparse points: '$relative'."
            printf '%s\t%s\n' "$encoded" "$kind" >>"$unsorted_index"
            printf '%s\t%s\t%s\n' "$kind" "$encoded" "$metadata" >>"$unsorted_state"
            continue
        fi
        metadata_is_regular "$metadata" ||
            fail "Snapshot content entries must be ordinary files or directories: '$relative'."
        kind=F
        size="$(metadata_size "$metadata")"
        [[ "$size" =~ ^[0-9]+$ ]] ||
            fail "Cannot determine snapshot content size: '$relative'."
        ((size <= max_content_bytes - total_content_bytes)) ||
            fail "Snapshot content exceeds the $max_content_bytes-byte regular-file limit."
        total_content_bytes=$((total_content_bytes + size))
        canonical_path_into canonical_entry "$path" true || return
        paths_equal "$canonical_entry" "$path" ||
            fail "Snapshot content may not traverse symbolic links or reparse points: '$relative'."
        printf '%s\t%s\n' "$encoded" "$kind" >>"$unsorted_index"
        printf '%s\t%s\n' "$kind" "$encoded" >>"$unsorted_state"
    done
    exec {find_fd}<&-
    if ! wait "$find_pid"; then
        fail "Cannot enumerate all snapshot contents beneath '$root'."
    fi
    LC_ALL=C sort -t $'\t' -k1,1 "$unsorted_index" >"$index_path" ||
        fail "Cannot sort snapshot contents beneath '$root'."
    LC_ALL=C sort "$unsorted_state" >"$state_path" ||
        fail "Cannot sort snapshot tree state beneath '$root'."
}

digest_snapshot_contents() {
    local root="$1" max_entries="${2:-$MAX_SNAPSHOT_ENTRIES}"
    local max_path_bytes="${3:-$MAX_SNAPSHOT_PATH_BYTES}"
    local max_content_bytes="${4:-$MAX_SNAPSHOT_CONTENT_BYTES}"
    local before_index before_state after_index after_state records
    local encoded kind relative path file_digest digest
    local LC_ALL=C
    before_index="$(mktemp "${TMPDIR:-/tmp}/installation-context-before-index.XXXXXX")" ||
        fail "Cannot stage the snapshot content index."
    before_state="$(mktemp "${TMPDIR:-/tmp}/installation-context-before-state.XXXXXX")" ||
        fail "Cannot stage the snapshot tree state."
    after_index="$(mktemp "${TMPDIR:-/tmp}/installation-context-after-index.XXXXXX")" ||
        fail "Cannot stage the snapshot content index."
    after_state="$(mktemp "${TMPDIR:-/tmp}/installation-context-after-state.XXXXXX")" ||
        fail "Cannot stage the snapshot tree state."
    records="$(mktemp "${TMPDIR:-/tmp}/installation-context-records.XXXXXX")" ||
        fail "Cannot stage the snapshot digest records."
    TEMP_FILES+=("$before_index" "$before_state" "$after_index" "$after_state" "$records")
    snapshot_tree_index \
        "$root" "$before_index" "$before_state" \
        "$max_entries" "$max_path_bytes" "$max_content_bytes"
    while IFS=$'\t' read -r encoded kind; do
        [[ "$kind" == F ]] || continue
        decode_hex_into relative "$encoded"
        [[ "$relative" == "snapshot-provenance.json" ]] && continue
        path="$root/$relative"
        open_regular_file_once "$path" "Snapshot content '$relative'" true
        digest_safe_file_fd_into file_digest
        finish_regular_file_once "$path" "Snapshot content '$relative'" true
        printf 'F\0%s\0%s\n' "$relative" "$file_digest" >>"$records"
    done <"$before_index"
    snapshot_tree_index \
        "$root" "$after_index" "$after_state" \
        "$max_entries" "$max_path_bytes" "$max_content_bytes"
    cmp -s -- "$before_state" "$after_state" ||
        fail "Snapshot content tree changed during hashing."
    digest="$(digest_file "$records")"
    [[ "$digest" =~ ^[0-9a-fA-F]{64}$ ]] ||
        fail "SHA-256 output is invalid."
    lowercase "$digest"
}

slugify() {
    local value
    value="$(printf '%s' "$1" | LC_ALL=C tr 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' 'abcdefghijklmnopqrstuvwxyz' |
        LC_ALL=C sed -E 's/[^a-z0-9]+/-/g; s/^-+//; s/-+$//')"
    printf '%s' "${value:-marketplace}"
}

percent_decode_unreserved() {
    local value="$1" prefix hex code character
    while matches "$value" '^([^%]*)%([0-9A-Fa-f]{2})(.*)$'; do
        prefix="${BASH_REMATCH[1]}"
        hex="${BASH_REMATCH[2]}"
        value="${BASH_REMATCH[3]}"
        code=$((16#$hex))
        printf -v character '%b' "\\x$hex"
        if ((code >= 48 && code <= 57)) ||
            ((code >= 65 && code <= 90)) ||
            ((code >= 97 && code <= 122)) ||
            [[ "$character" == [-._~] ]]; then
            printf '%s%s' "$prefix" "$character"
        else
            printf '%s%%%s' "$prefix" "$(uppercase "$hex")"
        fi
    done
    printf '%s' "$value"
}

percent_encode_path() {
    JSON_VALUE="$1" LC_ALL=C awk '
        function byte_value(character, candidate) {
            for (candidate = 1; candidate < 256; candidate++) {
                if (sprintf("%c", candidate) == character) return candidate
            }
            return 0
        }
        BEGIN {
            value = ENVIRON["JSON_VALUE"]
            for (index_value = 1; index_value <= length(value); index_value++) {
                character = substr(value, index_value, 1)
                code = byte_value(character)
                if ((code >= 48 && code <= 57) || (code >= 65 && code <= 90) || (code >= 97 && code <= 122) || character ~ /^[-._~\/!$&'\''()*+,;=:@%\[\]]$/) {
                    printf "%s", character
                } else {
                    printf "%%%02X", code
                }
            }
        }
    '
}

normalize_url_path() {
    local path="$1" part result="" separator=""
    local -a parts=() stack=()
    path="$(percent_encode_path "$path")"
    path="$(percent_decode_unreserved "$path")"
    IFS=/ read -r -a parts <<<"$path"
    for part in ${parts[@]+"${parts[@]}"}; do
        case "$part" in
            "")
                ((${#stack[@]} > 0)) && stack+=("")
                ;;
            .) ;;
            ..)
                ((${#stack[@]} > 0)) && unset "stack[$((${#stack[@]} - 1))]"
                ;;
            *) stack+=("$part") ;;
        esac
    done
    while ((${#stack[@]} > 0)) && [[ -z "${stack[${#stack[@]}-1]}" ]]; do
        unset "stack[$((${#stack[@]} - 1))]"
    done
    for part in ${stack[@]+"${stack[@]}"}; do
        result+="$separator$part"
        separator=/
    done
    printf '/%s' "$result"
}

valid_ipv6() {
    local address="$1" left right group count=0 compressed=false
    local -a groups=()
    [[ "$address" =~ ^[0-9A-Fa-f:]+$ && "$address" != *:::* ]] || return 1
    [[ "$address" != :* || "$address" == ::* ]] || return 1
    [[ "$address" != *: || "$address" == *:: ]] || return 1
    if [[ "$address" == *::* ]]; then
        compressed=true
        left="${address%%::*}"
        right="${address#*::}"
        [[ "$right" != *::* ]] || return 1
        IFS=: read -r -a groups <<<"$left"
        for group in ${groups[@]+"${groups[@]}"}; do
            [[ -z "$group" || "$group" =~ ^[0-9A-Fa-f]{1,4}$ ]] || return 1
            [[ -z "$group" ]] || count=$((count + 1))
        done
        IFS=: read -r -a groups <<<"$right"
        for group in ${groups[@]+"${groups[@]}"}; do
            [[ -z "$group" || "$group" =~ ^[0-9A-Fa-f]{1,4}$ ]] || return 1
            [[ -z "$group" ]] || count=$((count + 1))
        done
    else
        IFS=: read -r -a groups <<<"$address"
        for group in ${groups[@]+"${groups[@]}"}; do
            [[ "$group" =~ ^[0-9A-Fa-f]{1,4}$ ]] || return 1
            count=$((count + 1))
        done
    fi
    if [[ "$compressed" == true ]]; then
        ((count < 8))
    else
        ((count == 8))
    fi
}

normalize_git_url() {
    local candidate="$1" scheme authority path host port="" port_marker="" raw_port="" port_number percent_tail normalized_port
    [[ ! "$candidate" =~ [[:cntrl:]] ]] ||
        fail "A git source URL may not contain control characters."
    [[ -n "${candidate//[[:space:]]/}" ]] || fail "A git source requires url."
    candidate="${candidate#"${candidate%%[![:space:]]*}"}"
    candidate="${candidate%"${candidate##*[![:space:]]}"}"
    percent_tail="$candidate"
    while [[ "$percent_tail" == *%* ]]; do
        percent_tail="${percent_tail#*%}"
        [[ "$percent_tail" =~ ^[0-9A-Fa-f]{2} ]] ||
            fail "Git URL has a malformed percent-escape."
        percent_tail="${percent_tail:2}"
    done
    if matches "$candidate" '^[^/@:]+@([^/:]+):(.+)$'; then
        candidate="ssh://${BASH_REMATCH[1]}/${BASH_REMATCH[2]}"
    fi
    candidate="${candidate%%\#*}"
    candidate="${candidate%%\?*}"
    matches "$candidate" '^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]+)(/.*)?$' ||
        fail "Git URL must be absolute and include a host: $1"
    scheme="$(lowercase "${BASH_REMATCH[1]}")"
    authority="${BASH_REMATCH[2]}"
    path="${BASH_REMATCH[3]:-/}"
    authority="${authority##*@}"
    if matches "$authority" '^(\[[^]]+\])(:([0-9]*))?$'; then
        host="$(lowercase "${BASH_REMATCH[1]}")"
        port_marker="${BASH_REMATCH[2]:-}"
        raw_port="${BASH_REMATCH[3]:-}"
    elif matches "$authority" '^([^:]+)(:([0-9]*))?$'; then
        host="$(lowercase "${BASH_REMATCH[1]}")"
        port_marker="${BASH_REMATCH[2]:-}"
        raw_port="${BASH_REMATCH[3]:-}"
    else
        fail "Invalid git URL '$1'."
    fi
    if [[ "$host" == \[*\] ]]; then
        valid_ipv6 "${host:1:${#host}-2}" ||
            fail "Git URL has an invalid host: $1"
    else
        [[ "$host" =~ ^[a-z0-9._-]+$ ]] ||
            fail "Git URL has an invalid host: $1"
    fi
    if [[ -n "$port_marker" && -n "$raw_port" ]]; then
        normalized_port="$raw_port"
        while [[ ${#normalized_port} -gt 1 && "$normalized_port" == 0* ]]; do
            normalized_port="${normalized_port#0}"
        done
        if ((${#normalized_port} > 5)); then
            fail "Invalid git URL '$1'."
        fi
        port_number=$((10#$normalized_port))
        ((port_number <= 65535)) || fail "Invalid git URL '$1'."
        port=":$port_number"
        if [[ "$scheme" == http && "$port_number" == 80 ]] ||
            [[ "$scheme" == https && "$port_number" == 443 ]]; then
            port=""
        fi
    fi
    path="${path//\\//}"
    path="$(normalize_url_path "$path")"
    while [[ "$path" != / && "$path" == */ ]]; do
        path="${path%/}"
    done
    [[ "$(lowercase "$path")" == *.git ]] && path="${path:0:${#path}-4}"
    [[ "$path" == /* ]] || path="/$path"
    printf '%s://%s%s%s' "$scheme" "$host" "$port" "$path"
}

SOURCE_KIND=""
SOURCE_CANONICAL=""
SOURCE_REF=""

normalize_source() {
    local file="$1" prefix="$2" base_directory="${3:-}" from_receipt="${4:-false}"
    local kind canonical_input repository git_url opaque_id stable_id directory_path receipt_id
    json_optional_string_into kind "$file" "$(path_join "$prefix" kind)"
    if [[ -z "$kind" ]]; then
        json_optional_string_into kind "$file" "$(path_join "$prefix" source)"
    fi
    kind="$(lowercase "$kind")"
    kind="${kind#"${kind%%[![:space:]]*}"}"
    kind="${kind%"${kind##*[![:space:]]}"}"
    [[ "$kind" == local ]] && kind=directory
    [[ "$kind" == url ]] && kind=git
    json_optional_string_into SOURCE_REF "$file" "$(path_join "$prefix" ref)"
    json_optional_string_into canonical_input "$file" "$(path_join "$prefix" canonical)"
    if [[ "$from_receipt" == true && -z "$canonical_input" ]]; then
        fail "A receipt source requires canonical identity."
    fi

    case "$kind" in
        github)
            if [[ -n "$canonical_input" ]]; then
                [[ "$canonical_input" == github:* ]] ||
                    fail "Invalid canonical GitHub source '$canonical_input'."
                repository="${canonical_input#github:}"
            else
                json_optional_string_into repository "$file" "$(path_join "$prefix" repo)"
                if [[ -z "$repository" ]]; then
                    json_optional_string_into repository "$file" "$(path_join "$prefix" url)"
                fi
            fi
            repository="${repository#"${repository%%[![:space:]]*}"}"
            repository="${repository%"${repository##*[![:space:]]}"}"
            shopt -s nocasematch
            if matches "$repository" '^https?://github\.com/(.*)$'; then
                repository="${BASH_REMATCH[1]}"
            elif matches "$repository" '^ssh://git@github\.com/(.*)$'; then
                repository="${BASH_REMATCH[1]}"
            elif matches "$repository" '^git@github\.com:(.*)$'; then
                repository="${BASH_REMATCH[1]}"
            fi
            shopt -u nocasematch
            repository="${repository#/}"
            repository="${repository%/}"
            [[ "$(lowercase "$repository")" == *.git ]] && repository="${repository:0:${#repository}-4}"
            [[ "$repository" =~ ^[^/]+/[^/]+$ ]] ||
                fail "GitHub source requires owner/repository, got '$repository'."
            SOURCE_CANONICAL="github:$(lowercase "$repository")"
            ;;
        git)
            if [[ -n "$canonical_input" ]]; then
                [[ "$canonical_input" == git:* ]] ||
                    fail "Invalid canonical git source '$canonical_input'."
                git_url="${canonical_input#git:}"
            else
                json_optional_string_into git_url "$file" "$(path_join "$prefix" url)"
            fi
            SOURCE_CANONICAL="git:$(normalize_git_url "$git_url")" || return 1
            ;;
        opaque)
            if [[ -n "$canonical_input" ]]; then
                SOURCE_CANONICAL="$canonical_input"
            else
                json_optional_string_into opaque_id "$file" "$(path_join "$prefix" id)"
                if [[ -z "$opaque_id" ]]; then
                    json_optional_string_into opaque_id "$file" "$(path_join "$prefix" value)"
                fi
                [[ -n "${opaque_id//[[:space:]]/}" ]] ||
                    fail "An opaque source requires a non-empty id."
                SOURCE_CANONICAL="opaque:$opaque_id"
            fi
            [[ "$SOURCE_CANONICAL" == opaque:* ]] ||
                fail "Invalid canonical opaque source '$SOURCE_CANONICAL'."
            ;;
        directory)
            json_optional_string_into stable_id "$file" "$(path_join "$prefix" stableId)"
            stable_id="${stable_id#"${stable_id%%[![:space:]]*}"}"
            stable_id="${stable_id%"${stable_id##*[![:space:]]}"}"
            if [[ -n "$canonical_input" ]]; then
                if [[ "$canonical_input" == directory-id:* ]]; then
                    receipt_id="${canonical_input#directory-id:}"
                    receipt_id="${receipt_id#"${receipt_id%%[![:space:]]*}"}"
                    receipt_id="${receipt_id%"${receipt_id##*[![:space:]]}"}"
                    [[ -n "$receipt_id" ]] ||
                        fail "A canonical directory-id source requires a non-empty id."
                    SOURCE_CANONICAL="directory-id:$receipt_id"
                elif [[ "$canonical_input" == directory:* ]]; then
                    directory_path="${canonical_input#directory:}"
                    canonical_path_into directory_path "$directory_path" "$([[ "$from_receipt" == true ]] && printf false || printf true)" || return
                    SOURCE_CANONICAL="directory:$directory_path"
                else
                    fail "Invalid canonical directory source '$canonical_input'."
                fi
            elif [[ -n "$stable_id" ]]; then
                SOURCE_CANONICAL="directory-id:$stable_id"
            else
                json_optional_string_into directory_path "$file" "$(path_join "$prefix" path)"
                [[ -n "${directory_path//[[:space:]]/}" ]] ||
                    fail "A directory source requires a non-empty path or stableId."
                _win_path_into directory_path "$directory_path"
                if ! is_absolute "$directory_path"; then
                    [[ -n "$base_directory" ]] ||
                        fail "A relative directory source requires a declaration base directory."
                    directory_path="$base_directory/$directory_path"
                fi
                canonical_path_into directory_path "$directory_path" true || return
                SOURCE_CANONICAL="directory:$directory_path"
            fi
            ;;
        *) fail "Unsupported source kind '$kind'." ;;
    esac
    SOURCE_KIND="$kind"
}

SOURCE_RECORD=""
SOURCE_SHA256=""
SOURCE_FINGERPRINT=""
MARKETPLACE_ID=""

derive_identity() {
    local readable_name="$1" slug
    printf -v SOURCE_RECORD \
        'version:%s:%s\nkind:%s:%s\nsource:%s:%s\nref:%s:%s\n' \
        "$(utf8_length 1)" 1 \
        "$(utf8_length "$SOURCE_KIND")" "$SOURCE_KIND" \
        "$(utf8_length "$SOURCE_CANONICAL")" "$SOURCE_CANONICAL" \
        "$(utf8_length "$SOURCE_REF")" "$SOURCE_REF"
    SOURCE_SHA256="$(digest_record "$SOURCE_RECORD")"
    SOURCE_FINGERPRINT="sha256:$SOURCE_SHA256"
    slug="$(slugify "$readable_name")"
    MARKETPLACE_ID="$slug--${SOURCE_SHA256:0:16}"
}

assert_plugin_id() {
    local basename="${1%%.*}"
    matches "$1" '^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$' &&
        [[ "$1" != "." && "$1" != ".." ]] ||
        fail "Invalid filesystem-safe plugin id '$1'."
    case "$(uppercase "$basename")" in
        CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])
            fail "Invalid filesystem-safe plugin id '$1'."
            ;;
    esac
}

assert_marketplace_id() {
    matches "$1" '^[a-z0-9]+(-[a-z0-9]+)*--[0-9a-f]{16}$' ||
        fail "Invalid source-derived marketplace id '$1'."
}

assert_positive_integer() {
    [[ "$1" =~ ^[1-9][0-9]*$ ]] || fail "$2 must be an integer of at least 1."
}

assert_receipt_generation() {
    local value="$1" name="$2"
    assert_positive_integer "$value" "$name"
    if ((${#value} > 19)) ||
        { ((${#value} == 19)) && [[ "$value" > 9223372036854775807 ]]; }; then
        fail "$name exceeds the portable signed 64-bit maximum."
    fi
}

normalize_expected_generation_into() {
    local target="$1" value="$2" name="$3"
    [[ "$value" =~ ^[0-9]+$ ]] ||
        fail "Expected $name generation must be a non-negative integer."
    while [[ ${#value} -gt 1 && "${value:0:1}" == 0 ]]; do
        value="${value:1}"
    done
    if ((${#value} > 19)) ||
        { ((${#value} == 19)) && [[ "$value" > 9223372036854775807 ]]; }; then
        fail "Expected $name generation exceeds the portable signed 64-bit maximum."
    fi
    printf -v "$target" '%s' "$value"
}

assert_receipt_state() {
    case "$1" in
        active|inactive|orphaned|removing) ;;
        *) fail "$2 must be active, inactive, orphaned, or removing." ;;
    esac
}

EVIDENCE_PLUGIN_ID=""
EVIDENCE_READABLE_NAME=""
EVIDENCE_FOUND=false
LOCATOR_KIND=""
LOCATOR_COPILOT_HOME=""
LOCATOR_MARKETPLACE_KEY=""
LOCATOR_MARKETPLACE_ROOT=""
LOCATOR_DECLARED_IN=()

_path_chain_unlinked() { local t="$1" c p; [[ -n "$t" && "$t" == /* && "$t" != */../* && "$t" != */.. ]] || return 1; c="${t%/}"; : "${c:=/}"; while true; do [[ ! -L "$c" ]] || return 1; [[ "$c" == / ]] && return 0; p="${c%/*}"; c="${p:-/}"; done; }
_has_ordinary_plugin_json() { local d="$1" pj; for rel in plugin.json .github/plugin/plugin.json .claude-plugin/plugin.json; do pj="$d/$rel"; case "$rel" in .github/*) [[ ! -L "$d/.github" && ! -L "$d/.github/plugin" && ! -L "$pj" ]] || return 1;; .claude-plugin/*) [[ ! -L "$d/.claude-plugin" && ! -L "$pj" ]] || return 1;; *) [[ ! -L "$pj" ]] || return 1;; esac; [[ -e "$pj" ]] && { [[ -f "$pj" ]]; return $?; }; done; return 1; }
_js() { json_optional_string_into "$@"; }; _jt() { json_optional_type_path "$@"; }; _jp() { json_optional_path "$@"; }; _cp() { canonical_path_into "$@"; }; _pe() { paths_equal "$@"; }; _pw() { path_is_within "$@"; }; _pu() { _path_chain_unlinked "$@"; }; _lc() { lowercase "$@"; }; _wp() { _win_path_into "$@"; }
_nrel() { [[ -n "$1" && "$1" != [[:space:]]* && "$1" != *[[:space:]] && "$1" != *$'\n'* && "$1" != *$'\r'* && "$1" != /* && "$1" != *\\* && "$1" != *:* ]]; }
_ne() { [[ ! -e "$1" && ! -L "$1" ]]; }; _rf() { [[ -f "$1" && ! -L "$1" ]]; }
_vmp() {
    local d="$1" pid="${2:-}" m recs rk en es pn ps seg hp pd seen="|" cnt=0 hit=false; local -a sp=()
    [[ -d "$d" ]] && _ne "$d/.changefiles" || return 1
    for rel in .github/plugin/marketplace.json .claude-plugin/marketplace.json; do
        m="$d/$rel"
        if [[ "$rel" == .github/* ]]; then [[ ! -L "$d/.github" && ! -L "$d/.github/plugin" && ! -L "$m" ]] || return 1; else [[ ! -L "$d/.claude-plugin" && ! -L "$m" ]] || return 1; fi
        [[ -e "$m" ]] || continue; [[ -f "$m" && "$(_jt "$m" plugins)" == array ]] || return 1
        recs="$(INSTALLATION_CONTEXT_QUERY_PLUGIN="" LC_ALL=C awk -f "$JSON_QUERY" -v mode=directory "$m")" || return 1; cnt=0; seen="|"
        while IFS=: read -r rk en es; do
            [[ "$rk" == plugin ]] || continue; decode_hex_into pn "$en"; decode_hex_into ps "$es"
            [[ -n "${pn//[[:space:]]/}" && "$seen" != *"|$pn|"* ]] && _nrel "$ps" || return 1; seen+="$pn|"
            [[ -n "$pid" && "$pn" != "$pid" ]] && continue
            sp=(); IFS='/' read -r -a sp <<<"$ps"; hp=false; pd="$d"
            for seg in "${sp[@]}"; do [[ "$seg" != ".." ]] || return 1; [[ -n "$seg" && "$seg" != "." ]] && { hp=true; pd="$pd/$seg"; [[ ! -L "$pd" ]] || return 1; }; done
            [[ "$hp" == true && -d "$pd" ]] && _pw "$pd" "$d" && _has_ordinary_plugin_json "$pd" || return 1; cnt=$((cnt + 1)); hit=true
        done <<<"$recs"; [[ -n "$pid" ]] && { [[ "$hit" == true ]]; return $?; }; ((cnt > 0)) && return 0 || return 1
    done; return 1
}
_srel() { local tv="$1" root="$2" rel="$3" req="${4:-true}" c="$2" seg; local IFS='/'; local -a parts=(); _nrel "$rel" || return 1; read -r -a parts <<<"$rel"; ((${#parts[@]} > 0)) || return 1; for seg in "${parts[@]}"; do [[ -n "$seg" && "$seg" != . && "$seg" != .. ]] || return 1; c="$c/$seg"; [[ ! -L "$c" ]] && _ne "$c/.changefiles" || return 1; done; [[ -d "$c" ]] && { [[ "$req" != true ]] || _vmp "$c"; } && _pw "$c" "$root" && printf -v "$tv" '%s' "$c"; }
_unlinked_to() { local c="${1%/}" nr="${2%/}" nc="${3%/}" p cl; [[ "$1" == /* && "$1" != */../* && "$1" != */.. ]] || return 1; : "${c:=/}" "${nr:=/}" "${nc:=/}"; _is_win_shell && { _lc_into nr "$nr"; _lc_into nc "$nc"; }; while true; do [[ ! -L "$c" ]] && _ne "$c/.changefiles" || return 1; cl="$c"; _is_win_shell && _lc_into cl "$c"; [[ "$cl" == "$nr" || "$cl" == "$nc" ]] && return 0; p="${c%/*}"; p="${p:-/}"; [[ "$p" != "$c" ]] || return 1; c="$p"; done; }
_mroot() { local h="" c u="${HOME:-}"; _is_win_shell && [[ -n "${USERPROFILE:-}" ]] && u="$USERPROFILE"; _wp h "$u"; c="$h/.copilot-extensions"; [[ -n "$h" && -e "$c/install-footprint" ]] && _cp "$1" "$c" && return 0; printf -v "$1" '%s' "$DURABLE_HOME"; }
_sel_new() { local LC_ALL=C s="${1:-$DURABLE_HOME}/install-footprint" v="" sz; _pu "$s" && _rf "$s" && sz="$(wc -c < "$s")" && ((sz <= 32)) || return 1; IFS= read -r -d '' v < "$s" || true; ((${#v} == sz)) || return 1; v="${v#$'\xef\xbb\xbf'}"; v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"; _lc_into v "$v"; [[ "$v" == new ]]; }
_sch1() { local sc=""; _js sc "$1" schema; [[ "$sc" == "$2" && "$(_jt "$1" version)" == number && "$(_jp "$1" version)" == 1 ]]; }
_ord_pr() { _pu "$1" && [[ -d "$1" ]] && _ne "$1/.changefiles" && { [[ "${2:-}" == true ]] || _ne "$1/.local-promotion-in-progress.json"; }; }
_vpipe_hdr() { local r="$1" pp="$1/.github/release-pipeline-state.json" dh=""; [[ ! -L "$r/.github" ]] && _rf "$pp" && _sch1 "$pp" copilot-extensions.release-pipeline-state || return 1; _js dh "$pp" "last_promotion${SEP}dev_head"; [[ "$dh" =~ ^[0-9a-f]{40}$ ]]; }
_vpipe() { _vpipe_hdr "$1" && _vmp "$1" "${2:-}"; }
_vpo() {
    local d="$1" sp="$2" rd="$3"
    (
        local rr="${COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT:-}" ov fp mf pp k c t rc rt rmp="" lp es ep gt gr gm mpr mpd pt pr pd="" PF="promoted-footprint" CE="copilot-extensions"
        if [[ -z "$rr" ]]; then [[ "${COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE:-}" != 1 ]] || exit 1; ov="$DURABLE_HOME/$PF-override.json"; if ! _ne "$ov"; then _pu "$ov" && [[ -f "$ov" ]] && _sch1 "$ov" "$CE.$PF-override" || exit 1; _js rr "$ov" path; else _sel_new && rr="$DURABLE_HOME/main-marketplace" && ! _ne "$rr" || exit 1; fi; fi
        _wp rr "$rr"; _ord_pr "$rr" && _cp fp "$rr" && _unlinked_to "$rd" "$rr" "$fp" || exit 1; mf="$fp/$PF.json"; pp="$fp/.github/release-pipeline-state.json"
        if ! _ne "$mf"; then
            _rf "$mf" && _sch1 "$mf" "$CE.$PF" || exit 1; _js k "$mf" kind; _js c "$mf" source_commit; _js t "$mf" source_tree; [[ "$k" == local-promotion && "$c" =~ ^[0-9a-f]{40}$ && "$t" =~ ^[0-9a-f]{40}$ ]] || exit 1
            gt="$(_jt "$mf" generation_dir)"; [[ -z "$gt" || "$gt" == null ]] || { [[ "$gt" == string ]] && _js gr "$mf" generation_dir && _srel gm "$fp" "$gr" false && ! _pe "$gm" "$fp" || exit 1; }
            [[ "$(_jt "$mf" marketplace_dir)" == string ]] && _js mpr "$mf" marketplace_dir && _srel mpd "$fp" "$mpr" true || exit 1; [[ -n "$gt" && "$gt" != null ]] && _pe "$mpd" "$fp" && exit 1
            pt="$(_jt "$mf" persistent_marketplace_dir)"; [[ -z "$pt" || "$pt" == null ]] || { [[ "$pt" == string ]] && _js pr "$mf" persistent_marketplace_dir && _srel pd "$fp" "$pr" true && ! _pe "$pd" "$fp" || exit 1; }
            _pe "$d" "$mpd" && exit 0; [[ -n "$pd" ]] && _pe "$d" "$pd" && exit 0
            _rf "$fp/marketplace-manifest.json" && (_js rc "$fp/marketplace-manifest.json" source_commit; _js rt "$fp/marketplace-manifest.json" source_tree; [[ "$rc" == "$c" && "$rt" == "$t" ]] && _srel rmp "$fp" marketplace true && _pe "$d" "$rmp") 2>/dev/null && exit 0
            if [[ -d "$fp/generations" && ! -L "$fp/generations" && -d "$d" && ! -L "$d" ]] && _pw "$d" "$fp/generations" && _vmp "$d"; then lp="$DURABLE_HOME/agent-worktrees/$PF-overlays.json"; if _pu "$lp" && [[ -f "$lp" ]] && _sch1 "$lp" "$CE.$PF-overlays"; then local cs pfx mkt; _cp cs "$sp" || exit 1; pfx="entries${SEP}${cs}${SEP}"; _js mkt "$lp" "${pfx}marketplace"; _js es "$lp" "${pfx}value${SEP}source${SEP}source"; _js ep "$lp" "${pfx}value${SEP}source${SEP}path"; _wp ep "$ep"; [[ "$mkt" == "$CE" && ( "$es" == directory || "$es" == local ) && "$ep" == /* ]] && _pe "$ep" "$d" && exit 0; fi; fi; exit 1
        elif ! _ne "$pp"; then _vpipe "$fp" && _pe "$d" "$fp" && exit 0; fi; exit 1
    ) 2>/dev/null
}
_vsmr() { local sr="" rm mr rdy="${3:-true}" pid="${4:-}"; _mroot sr 2>/dev/null || sr="$DURABLE_HOME"; for sr in "$sr" "$DURABLE_HOME"; do (_sel_new "$sr" && rm="$sr/main-marketplace" && _ord_pr "$rm" "$([[ "$rdy" == true ]] && echo false || echo true)" && _cp mr "$rm" && _unlinked_to "$2" "$rm" "$mr" && _pe "$1" "$mr" && { [[ "$rdy" != true ]] || _vpipe "$mr" "$pid"; }) 2>/dev/null && { printf '%s' "$sr"; return 0; }; done; return 1; }
_jstr() { (local v=""; _js v "$1" "$2" && printf '%s' "$v") 2>/dev/null || true; }
_gh_repo() { local k="$1" c t; _lc_into c "$2"; [[ -z "$3" ]] || return 1; [[ "$k" == github && "$c" == github:*/* ]] && { printf '%s' "${c#github:}"; return 0; }; [[ "$k" == git && "$c" == git:https://github.com/*/* ]] && { t="${c#git:https://github.com/}"; [[ "$t" != */*/* ]] && printf '%s' "$t" && return 0; }; return 1; }
_lc_into() { if ((BASH_VERSINFO[0] >= 4)); then printf -v "$1" '%s' "${2,,}"; else printf -v "$1" '%s' "$(printf '%s' "$2" | tr 'A-Z' 'a-z')"; fi; }
_ul_np_into() { local _t="$1" _s="$2" _w="$3" _ls=""; if [[ "$_w" == 1 ]]; then _s="${_s//\\//}"; _lc_into _ls "$_s"; if [[ "$_ls" == //\?/unc/* ]]; then _s="//${_s:8}"; elif [[ "$_s" == //\?/* || "$_s" == //./* ]]; then _s="${_s:4}"; fi; [[ "$_s" =~ ^([A-Za-z]):(/.*)?$ ]] && _s="/${BASH_REMATCH[1]}${BASH_REMATCH[2]:-/}"; _lc_into _s "$_s"; fi; [[ "$_s" == /* && "$_s" != */../* && "$_s" != */.. ]] || { printf -v "$_t" ''; return 1; }; while [[ "${#_s}" -gt 1 && "$_s" == */ ]]; do _s="${_s%/}"; done; printf -v "$_t" '%s' "$_s"; }
resolve_standing_main_logical_source() {
    local d="$1" sp="$2" ch="$3" sr="${4:-$DURABLE_HOME}" pid="${5:-}" lp cs cw dw w=0 cn dn dm tag ht hv v
    local ss="" sp0="" pb="" ps="" pp="" hpt="" hpv="" ust="" pvt="" ok=0 sn="" fus=0 pk="" ur="" uu="" up="" uf="" ucp="" wn="" _UJ=""
    local us="" ur0="" uu0="" up0="" uf0="" ps0="" pr0="" pu0="" pp0="" pf0=""
    _SM_HP=false; lp="$sr/agent-worktrees/promoted-user-marketplace.json"; _pu "$lp" && [[ -f "$lp" ]] && _cp cs "$sp" 2>/dev/null || return 1
    cw="$cs"; dw="$d"; if _is_win_shell; then w=1; _win_native_into cw "$cs"; _win_native_into dw "$d"; fi
    _ul_np_into cn "$cw" "$w" && _ul_np_into dn "$dw" "$w" || return 1
    dm="$({ head -c 65537 -- "$lp" 2>/dev/null && printf 'X'; } | INSTALLATION_CONTEXT_LEDGER_TARGET="$cn" LC_ALL=C awk -f "$JSON_QUERY" -v mode=ledger -v is_win="$w" 2>/dev/null)" || return 1
    while IFS=$'\t' read -r tag ht hv; do
        case "$tag" in ust) ust="$ht"; continue ;; pvt) pvt="$ht"; continue ;; hp) hpt="$ht"; [[ "$ht" == boolean ]] && decode_hex_into hpv "$hv"; continue ;; pb) [[ "$ht" == boolean ]] && decode_hex_into pb "$hv"; continue ;; esac
        [[ "$ht" == string ]] || continue; decode_hex_into v "$hv"
        case "$tag" in ss|ps|us|ps0) _lc_into "$tag" "$v" ;; sp0|pp|ur0|uu0|up0|uf0|pr0|pu0|pp0|pf0) printf -v "$tag" '%s' "$v" ;; esac
    done <<<"$dm"
    [[ "$ss" == directory || "$ss" == local ]] && _ul_np_into sn "$sp0" "$w" 2>/dev/null && [[ "$sn" == "$dn" ]] && ok=1
    [[ "$ok" == 0 && "$pb" == true && ( "$ps" == directory || "$ps" == local ) ]] && _ul_np_into sn "$pp" "$w" 2>/dev/null && [[ "$sn" == "$dn" ]] && ok=1
    [[ "$ok" == 1 ]] || return 1; [[ "$hpt" == boolean && "$hpv" == true ]] && _SM_HP=true
    if [[ -n "$ust" && "$ust" != null ]]; then [[ "$ust" == object ]] || return 1; fus=1; pk="$us"; ur="$ur0"; uu="$uu0"; up="$up0"; uf="$uf0"
    else [[ "$hpt" == boolean ]] || return 1; [[ "$hpv" == false ]] && { SOURCE_KIND=github; SOURCE_CANONICAL=github:thomasmichon/copilot-extensions; SOURCE_REF=""; return 0; }; [[ "$pvt" == object ]] || return 1; pk="$ps0"; ur="$pr0"; uu="$pu0"; up="$pp0"; uf="$pf0"; fi
    if [[ "$fus" == 1 && ( "$pk" == directory || "$pk" == local ) ]]; then
        _wp up "$up"; [[ "$up" == /* ]] && _pu "$up" && _cp ucp "$up" false 2>/dev/null && _pw "$ucp" "$sr" && { _win_native_into wn "$ucp"; if [[ "$wn" != "$ucp" ]] && _has_dir_spec "$ucp" "$sr" "$pid" "$uf" && ! _has_dir_spec "$wn" "$sr" "$pid" "$uf"; then SOURCE_CANONICAL="directory:$ucp"; else SOURCE_CANONICAL="directory:$wn"; fi; SOURCE_KIND=directory; SOURCE_REF="$uf"; return 0; }; return 1
    fi
    [[ -n "$pk" && "$pk" != directory && "$pk" != local ]] || return 1
    if [[ "$pk" == github && "$ur" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then local _lr; _lc_into _lr "$ur"; _lr="${_lr%.git}"; [[ "$_lr" != */ ]] && { SOURCE_KIND=github; SOURCE_CANONICAL="github:$_lr"; SOURCE_REF="$uf"; return 0; }; fi
    _UJ="{\"source\":$(json_quote "$pk")"; [[ -n "$ur" ]] && _UJ+=",\"repo\":$(json_quote "$ur")"; [[ -n "$uu" ]] && _UJ+=",\"url\":$(json_quote "$uu")"; [[ -n "$uf" ]] && _UJ+=",\"ref\":$(json_quote "$uf")"; _UJ+="}"
    local _ns _nk _nc _nr; _ns="$(normalize_source "@_UJ" "" "$ch" 2>/dev/null && printf '%s\n%s\n%s.\n' "$SOURCE_KIND" "$SOURCE_CANONICAL" "$SOURCE_REF")" || return 1
    { IFS= read -r _nk; IFS= read -r _nc; IFS= read -r _nr || true; } <<<"$_ns"; SOURCE_KIND="$_nk"; SOURCE_CANONICAL="$_nc"; SOURCE_REF="${_nr%.}"; return 0
}
_chk_usp() { [[ ! -L "$1" && -f "$1" && -r "$1" ]] || fail "User settings '$1' unreadable."; local m s; m="$(stat_file_metadata "$1")" && s="$(metadata_size "$m")" && [[ "$s" =~ ^[0-9]+$ ]] || fail "Cannot stat '$1'."; ((s <= 2097152)) || fail "User settings '$1' exceeds 2097152 bytes."; }
resolve_installed_evidence() {
    local pl="$1" ch="$2" pr="$3" inst rel k pn fi="" sid sp dp pfx dt hc=false is_st is_hp ddir rdp ap=true rk rc rr vsr u
    local -a sps=("$ch/settings.json" "$ch/settings.local.json") lb=(user user-local) bs=("$ch" "$ch") lo=(false false) dk=() dc=() dr=() dl=() dpth=() dloc=() drp=() dst=() dhp=()
    EVIDENCE_FOUND=false; _cp inst "$ch/installed-plugins" || return; [[ "$pl" == "$inst/"* ]] || return 0
    rel="${pl#"$inst/"}"; k="${rel%%/*}"; pn="${rel#*/}"
    [[ "$rel" != */*/* && "$rel" == */* && -n "$k" && -n "$pn" ]] || fail "Installed payload must be exactly <copilot-home>/installed-plugins/<key>/<plugin>: $pl"
    if [[ -n "$pr" ]]; then local q="project:$pr"; sps+=("$pr/.claude/settings.json" "$pr/.claude/settings.local.json" "$pr/.github/copilot/settings.json" "$pr/.github/copilot/settings.local.json"); lb+=("$q" "$q" "$q" "$q"); bs+=("$pr" "$pr" "$pr" "$pr"); lo+=(false false false true); fi
    for ((i=0;i<${#sps[@]};i++)); do
        sp="${sps[i]}"; u=0; [[ "${lb[i]}" == user* ]] && u=1
        if [[ -n "${_SM_C_SP:-}" && "$sp" == "$_SM_C_SP" ]]; then
            SOURCE_KIND="$_SM_C_K"; SOURCE_CANONICAL="$_SM_C_C"; SOURCE_REF="$_SM_C_R"; is_st=true; is_hp="$_SM_C_HP"; rdp=""
        else
            if ((u)); then [[ -e "$sp" || -L "$sp" ]] || continue; _chk_usp "$sp"; else [[ -f "$sp" ]] || continue; fi
            dp="extraKnownMarketplaces${SEP}${k}"; JSON_ALLOW_BANNER=$u
            dt="$(_jt "$sp" "$dp")" || { JSON_ALLOW_BANNER=0; return 1; }; if [[ -z "$dt" ]]; then JSON_ALLOW_BANNER=0; continue; fi; pfx="${dp}${SEP}source"
            [[ "$(_jt "$sp" "$pfx")" == object ]] || { JSON_ALLOW_BANNER=0; fail "Marketplace '$k' has no source in '$sp'."; }
            rdp=""; ((u)) || [[ "${lo[i]}" == true ]] && { _js rdp "$sp" "${pfx}${SEP}path"; _wp rdp "$rdp"; [[ -n "$rdp" && "$rdp" != /* ]] && rdp="${bs[i]}/$rdp"; }
            normalize_source "$sp" "$pfx" "${bs[i]}" || { JSON_ALLOW_BANNER=0; return 1; }; JSON_ALLOW_BANNER=0; is_st=false; is_hp=false
            ((u)) && [[ "$k" == copilot-extensions && "$SOURCE_KIND" == directory && -z "$SOURCE_REF" && "$SOURCE_CANONICAL" == directory:* ]] && { ddir="${SOURCE_CANONICAL#directory:}"; vsr="$(_vsmr "$ddir" "$rdp" false)" && resolve_standing_main_logical_source "$ddir" "$sp" "$ch" "$vsr" "$pn" && { is_st=true; is_hp="$_SM_HP"; } || true; }
        fi
        sid="$SOURCE_KIND"$'\n'"$SOURCE_CANONICAL"$'\n'"$SOURCE_REF"; dk+=("$SOURCE_KIND"); dc+=("$SOURCE_CANONICAL"); dr+=("$SOURCE_REF"); dl+=("${lb[i]}"); dpth+=("$sp"); dloc+=("${lo[i]}"); drp+=("$rdp"); dst+=("$is_st"); dhp+=("$is_hp")
        if [[ -z "$fi" ]]; then fi="$sid"; rk="$SOURCE_KIND"; rc="$SOURCE_CANONICAL"; rr="$SOURCE_REF"; elif [[ "$sid" != "$fi" ]]; then hc=true; fi
    done
    ((${#dl[@]} > 0)) || fail "No user or explicit project extraKnownMarketplaces declaration found for installed key '$k'."
    LOCATOR_DECLARED_IN=()
    if [[ "$hc" == true ]]; then
        if [[ "$k" == copilot-extensions ]]; then
            local -a rem=(); local ds=false doff="${COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE:-}"
            for ((i=0;i<${#dl[@]};i++)); do [[ "${dloc[i]}" == true && "${dk[i]}" == directory && -z "${dr[i]}" && "${dc[i]}" == directory:* ]] && (_vpo "${dc[i]#directory:}" "${dpth[i]}" "${drp[i]}" || ([[ "$doff" != 1 ]] && _vsmr "${dc[i]#directory:}" "${drp[i]}" true "$pn" >/dev/null)) && continue; rem+=("$i"); done
            for ds in false true; do
                fi=""; hc=false; ap=true; LOCATOR_DECLARED_IN=()
                for i in ${rem[@]+"${rem[@]}"}; do [[ "$ds" == true && "${dst[i]}" == true ]] && continue; [[ "${dl[i]}" == project:* ]] || ap=false; sid="${dk[i]}"$'\n'"${dc[i]}"$'\n'"${dr[i]}"; if [[ -z "$fi" ]]; then fi="$sid"; rk="${dk[i]}"; rc="${dc[i]}"; rr="${dr[i]}"; elif [[ "$sid" != "$fi" ]]; then hc=true; fi; LOCATOR_DECLARED_IN+=("${dl[i]}"); done
                [[ "$ds" == true && "$ap" != true ]] && hc=true
                if [[ "$hc" == false && ${#LOCATOR_DECLARED_IN[@]} -gt 0 ]]; then
                    if [[ "$ds" == true ]]; then
                        local si="" stc=false shp=true snp=true sk="" sc="" sr="" g1="" g2=""; local -a sl=()
                        for i in ${rem[@]+"${rem[@]}"}; do [[ "${dst[i]}" == true ]] || continue; [[ "${dhp[i]}" == true ]] && snp=false || shp=false; sid="${dk[i]}"$'\n'"${dc[i]}"$'\n'"${dr[i]}"; sl+=("${dl[i]}"); if [[ -z "$si" ]]; then si="$sid"; sk="${dk[i]}"; sc="${dc[i]}"; sr="${dr[i]}"; elif [[ "$sid" != "$si" ]]; then stc=true; fi; done
                        if [[ -z "$si" ]]; then hc=true; elif [[ "$snp" == true ]]; then :; elif [[ "$stc" == false && "$shp" == true ]] && g1="$(_gh_repo "$sk" "$sc" "$sr")" && g2="$(_gh_repo "$rk" "$rc" "$rr")" && [[ "$g1" == "$g2" ]]; then rk="$sk"; rc="$sc"; rr="$sr"; LOCATOR_DECLARED_IN=("${sl[@]}"); else hc=true; fi
                    fi; break
                fi
            done
        fi
        [[ "$hc" == true || ${#LOCATOR_DECLARED_IN[@]} -eq 0 ]] && fail "Conflicting declarations for marketplace key '$k'. Supply explicit management provenance."
    else LOCATOR_DECLARED_IN=("${dl[@]}"); fi
    SOURCE_KIND="$rk"; SOURCE_CANONICAL="$rc"; SOURCE_REF="$rr"; EVIDENCE_PLUGIN_ID="$pn"; EVIDENCE_READABLE_NAME="$k"; LOCATOR_KIND=installed; LOCATOR_COPILOT_HOME="$ch"; LOCATOR_MARKETPLACE_KEY="$k"; EVIDENCE_FOUND=true; return 0
}

resolve_legacy_snapshot_evidence() {
    local payload="$1" requested_plugin_id="$2" receipt schema version snapshots root selected stamped
    local action operative rebind plugin manifest_plugin marketplace fingerprint record source_prefix
    EVIDENCE_FOUND=false
    receipt="$payload/snapshot-provenance.json"
    [[ -e "$receipt" || -L "$receipt" ]] || return 0
    json_optional_string_into schema "$receipt" schema
    [[ "$schema" == copilot-extensions.legacy-snapshot-source ]] || return 0
    assert_json_type "$receipt" version number 'legacy snapshot source version'
    version="$(json_optional_path "$receipt" version)"
    [[ "$version" == 1 || "$version" == 2 ]] || fail 'Legacy snapshot source has an unsupported version.'
    dirname_into snapshots "$payload" || return
    dirname_into root "$snapshots" || return
    [[ "${snapshots##*/}" == snapshots && -f "$receipt" && ! -L "$receipt" ]] ||
        fail 'Legacy snapshot source must be an ordinary snapshot-local file.'
    [[ -f "$root/payload-dir" && ! -L "$root/payload-dir" ]] ||
        fail 'Legacy snapshot redirect must be an ordinary file.'
    selected="$(cat -- "$root/payload-dir")" || fail 'Cannot read legacy snapshot redirect.'
    read_runtime_marker_into stamped "$root/stamped-version" 'Legacy snapshot version'
    local snapshot_id="${payload##*/}" payload_version="${payload##*/}"
    if [[ "$version" == 2 ]]; then
        json_optional_string_into snapshot_id "$receipt" snapshotId
        json_optional_string_into payload_version "$receipt" payloadVersion
        [[ -n "$snapshot_id" && -n "$payload_version" ]] ||
            fail 'Legacy snapshot source requires snapshot identity and payload version.'
    fi
    is_absolute "$selected" && paths_equal "$selected" "$payload" &&
        [[ "$snapshot_id" == "${payload##*/}" && "$stamped" == "$payload_version" ]] ||
        fail 'Legacy snapshot source does not describe the selected snapshot.'
    json_optional_string_into action "$receipt" "$(path_join resolution action)"
    assert_json_type "$receipt" "$(path_join resolution operative)" boolean 'resolution operative'
    assert_json_type "$receipt" "$(path_join resolution rebindRequired)" boolean 'resolution rebindRequired'
    operative="$(json_optional_path "$receipt" "$(path_join resolution operative)")"
    rebind="$(json_optional_path "$receipt" "$(path_join resolution rebindRequired)")"
    [[ "$action" == resolve && "$operative" == false && "$rebind" == false ]] ||
        fail 'Legacy snapshot source requires a canonical read-only resolution.'
    json_optional_string_into plugin "$receipt" "$(path_join resolution pluginId)"
    assert_plugin_id "$plugin"
    [[ -z "$requested_plugin_id" || "$plugin" == "$requested_plugin_id" ]] ||
        fail 'Legacy snapshot source identifies another plugin.'
    json_optional_string_into manifest_plugin "$payload/plugin.json" name
    [[ "$manifest_plugin" == "$plugin" ]] ||
        fail 'Legacy snapshot source does not match its payload plugin.'
    source_prefix="$(path_join resolution source)"
    normalize_source "$receipt" "$source_prefix" "" true
    json_optional_string_into marketplace "$receipt" "$(path_join resolution marketplaceId)"
    assert_marketplace_id "$marketplace"
    EVIDENCE_READABLE_NAME="${marketplace%--*}"
    derive_identity "$EVIDENCE_READABLE_NAME"
    json_optional_string_into fingerprint "$receipt" "$(path_join resolution sourceFingerprint)"
    json_optional_string_into record "$receipt" "$(path_join "$source_prefix" record)"
    [[ "$MARKETPLACE_ID" == "$marketplace" && "$SOURCE_FINGERPRINT" == "$fingerprint" &&
       "$SOURCE_RECORD" == "$record" ]] ||
        fail 'Legacy snapshot source identity does not match its canonical fingerprint.'
    EVIDENCE_PLUGIN_ID="$plugin"
    LOCATOR_KIND=""
    EVIDENCE_FOUND=true
}

_any_own() { local dr prf; for dr in "$1" "$DURABLE_HOME"; do prf="${dr%/*}"; : "${prf:=/}"; [[ -d "$dr/marketplaces" ]] || { [[ -n "$2" && -f "$prf/.$2/deploy-manifest.json" ]]; } && return 0; done; return 1; }
_has_dir_spec() {
    local nm="$1" sr="$2" pid="$3" ref="${4:-}" dr fp mid ns dm prf
    _any_own "$sr" "$pid" || return 1
    (SOURCE_KIND=directory; SOURCE_CANONICAL="directory:$nm"; SOURCE_REF="$ref"; derive_identity copilot-extensions || exit 1; fp="$SOURCE_FINGERPRINT"; mid="$MARKETPLACE_ID"; for dr in "$sr" "$DURABLE_HOME"; do ns="$dr/marketplaces/$mid/namespace.json"; [[ -f "$ns" ]] && validate_namespace_receipt "$ns" "$dr" 2>/dev/null && [[ "$NS_FINGERPRINT" == "$fp" ]] && exit 0; prf="${dr%/*}"; : "${prf:=/}"; [[ -n "$pid" ]] && dm="$prf/.$pid/deploy-manifest.json" && _pu "$dm" && _rf "$dm" && [[ "$(_jstr "$dm" "commandBinding${SEP}sourceFingerprint")" == "$fp" && "$(_jstr "$dm" "commandBinding${SEP}pluginId")" == "$pid" ]] && exit 0; done; exit 1) 2>/dev/null
}
_has_dir_owner() { local wn=""; _any_own "$2" "$3" || return 1; _has_dir_spec "$1" "$2" "$3" && return 0; _win_native_into wn "$1"; [[ "$wn" != "$1" ]] && _has_dir_spec "$wn" "$2" "$3"; }
resolve_directory_evidence() {
    local payload="$1" requested_plugin_id="$2" copilot_home="${3:-}" project_root="${4:-}" cursor manifest relative plugin_root source_base
    local name source_path candidate matches matched_name manifest_name records kind encoded_name encoded_source
    local -a manifests=(
        ".github/plugin/marketplace.json"
        "marketplace.json"
        ".plugin/marketplace.json"
        ".claude-plugin/marketplace.json"
    )
    EVIDENCE_FOUND=false
    resolve_legacy_snapshot_evidence "$payload" "$requested_plugin_id"
    [[ "$EVIDENCE_FOUND" == false ]] || return 0
    cursor="$payload"
    while :; do
        for relative in ${manifests[@]+"${manifests[@]}"}; do
            manifest="$cursor/$relative"
            [[ -f "$manifest" ]] || continue
            records="$(
                INSTALLATION_CONTEXT_QUERY_PLUGIN="$requested_plugin_id" LC_ALL=C \
                    awk -f "$JSON_QUERY" -v mode=directory "$manifest"
            )" || fail "Cannot read directory marketplace evidence in '$manifest'."
            source_base="$cursor"
            matches=0
            matched_name=""
            while IFS=: read -r kind encoded_name encoded_source; do
                case "$kind" in
                    root)
                        decode_hex_into plugin_root "$encoded_name"
                        if [[ -n "$plugin_root" ]]; then
                            ! is_absolute "$plugin_root" || fail "Marketplace metadata.pluginRoot must be relative in '$manifest'."
                            [[ "/$plugin_root/" != */../* ]] || fail "Marketplace metadata.pluginRoot may not escape '$cursor'."
                            canonical_path_into source_base "$cursor/$plugin_root" || return
                            path_is_within "$source_base" "$cursor" ||
                                fail "Marketplace metadata.pluginRoot escapes '$cursor'."
                        fi
                        ;;
                    plugin)
                        decode_hex_into name "$encoded_name"
                        decode_hex_into source_path "$encoded_source"
                        [[ -n "$source_path" ]] || continue
                        ! is_absolute "$source_path" || fail "Marketplace plugin source must be relative and remain beneath '$cursor'."
                        [[ "/$source_path/" != */../* ]] || fail "Marketplace plugin source must be relative and remain beneath '$cursor'."
                        canonical_path_into candidate "$source_base/$source_path" || return
                        path_is_within "$candidate" "$cursor" ||
                            fail "Marketplace plugin source escapes '$cursor'."
                        if [[ -e "$candidate" ]] && paths_equal "$candidate" "$payload"; then
                            matches=$((matches + 1))
                            matched_name="$name"
                        fi
                        ;;
                    marketplace)
                        decode_hex_into manifest_name "$encoded_name"
                        ;;
                    *) fail "Invalid directory marketplace evidence in '$manifest'." ;;
                esac
            done <<<"$records"
            ((matches == 1)) ||
                fail "Marketplace manifest '$manifest' does not contain exactly one plugin entry resolving to '$payload'."
            SOURCE_KIND=directory
            canonical_path_into LOCATOR_MARKETPLACE_ROOT "$cursor" true || return
            SOURCE_CANONICAL="directory:$LOCATOR_MARKETPLACE_ROOT"
            SOURCE_REF=""
local _is_sm=false _mr="$LOCATOR_MARKETPLACE_ROOT"
if [[ "$manifest_name" == copilot-extensions && "${_mr##*/}" == main-marketplace && -n "$copilot_home" && ( -e "$copilot_home/settings.json" || -L "$copilot_home/settings.json" ) ]]; then
local _sp="$copilot_home/settings.json" _sc="" _mr2="" _okc=0
_mroot _sc 2>/dev/null || _sc="$DURABLE_HOME"
for _sc in "$_sc" "$DURABLE_HOME"; do _sel_new "$_sc" && _cp _mr2 "$_sc/main-marketplace" 2>/dev/null && _pe "$_mr" "$_mr2" 2>/dev/null && { _okc=1; break; }; done
if ((_okc)); then
[[ ! -L "$_sp" && -f "$_sp" && -r "$_sp" ]] || fail "User settings '$_sp' unreadable."
local _p="extraKnownMarketplaces${SEP}copilot-extensions${SEP}source" _sf="" _rc=0 _ft _fk _fv _sk="" _kd="" _cn="" _r="" _nr="" _sid="" _ok=1 _v="" _nc="" _ccn="" _co _ck _cc _cr _g1 _g2
_sf="$({ head -c 2097153 -- "$_sp" 2>/dev/null && printf 'X'; } | LC_ALL=C awk -f "$JSON_QUERY" -v mode=source-fields -v allow_banner=1 -v query_path="$_p" 2>/dev/null)" || _rc=$?
case "$_rc" in 0) ;; 3) _sf="" ;; 6) fail "User settings '$_sp' exceeds 2097152 bytes." ;; 7) fail "Cannot read '$_sp'." ;; *) fail "Invalid user settings '$_sp'." ;; esac
if [[ -n "$_sf" ]]; then
while IFS=$'\t' read -r _fk _ft _fv; do case "$_fk" in
source) [[ "$_ft" == string ]] && { decode_hex_into _sk "$_fv"; _lc_into _sk "$_sk"; } || _ok=0 ;;
kind) [[ "$_ft" == string ]] && { decode_hex_into _kd "$_fv"; _lc_into _kd "$_kd"; } || [[ "$_ft" == null ]] || _ok=0 ;;
canonical) [[ "$_ft" == string ]] && decode_hex_into _cn "$_fv" || [[ "$_ft" == null ]] || _ok=0 ;;
path) [[ "$_ft" == string ]] && decode_hex_into _r "$_fv" || [[ "$_ft" == null ]] || _ok=0 ;;
ref) [[ "$_ft" == string ]] && decode_hex_into _nr "$_fv" || [[ "$_ft" == null ]] || _ok=0 ;;
stableId) [[ "$_ft" == string ]] && decode_hex_into _sid "$_fv" || [[ "$_ft" == null ]] || _ok=0 ;;
esac; done <<<"$_sf"
if ((_ok)) && [[ ("$_sk" == directory || "$_sk" == local) && (-z "$_kd" || "$_kd" == directory || "$_kd" == local) && -z "$_nr$_sid" && -n "$_r" ]]; then
if [[ -n "$_cn" ]]; then [[ "$_cn" == directory:* ]] && { _cn="${_cn#directory:}"; _wp _cn "$_cn"; [[ "$_cn" != /* ]] && _cn="$copilot_home/$_cn"; _cp _ccn "$_cn" false 2>/dev/null && _pe "$_ccn" "$_mr" 2>/dev/null; } || _ok=0; fi
if ((_ok)); then
_wp _r "$_r"; [[ "$_r" != /* ]] && _r="$copilot_home/$_r"
if _ord_pr "$_sc/main-marketplace" true && _unlinked_to "$_r" "$_sc/main-marketplace" "$_mr2" && _cp _nc "$_r" false 2>/dev/null && _pe "$_nc" "$_mr" 2>/dev/null && ! _has_dir_owner "$_mr" "$_sc" "$matched_name" && resolve_standing_main_logical_source "$_mr" "$_sp" "$copilot_home" "$_sc" "$matched_name"; then
_v="$_sc"
if ! _ne "$_mr/.local-promotion-in-progress.json" || ! _vpipe_hdr "$_mr" || ! { [[ "$relative" == .github/plugin/marketplace.json || "$relative" == .claude-plugin/marketplace.json ]] && _pu "$manifest" && _has_ordinary_plugin_json "$payload"; }; then fail "Standing mirror '$_mr' is being refreshed; retry."; fi
_is_sm=true
if [[ "$_SM_HP" != true && -n "$project_root" ]]; then
_SM_C_SP="$_sp" _SM_C_DIR="$_mr" _SM_C_K="$SOURCE_KIND" _SM_C_C="$SOURCE_CANONICAL" _SM_C_R="$SOURCE_REF" _SM_C_HP="$_SM_HP"
_co="$(resolve_installed_evidence "$copilot_home/installed-plugins/copilot-extensions/$matched_name" "$copilot_home" "$project_root" 2>/dev/null && printf '%s\n%s\n%s.\n' "$SOURCE_KIND" "$SOURCE_CANONICAL" "$SOURCE_REF")" || _co=""
_SM_C_SP=""
[[ -n "$_co" ]] && { { IFS= read -r _ck; IFS= read -r _cc; IFS= read -r _cr || true; } <<<"$_co"; _cr="${_cr%.}"; _g1="$(_gh_repo "$SOURCE_KIND" "$SOURCE_CANONICAL" "$SOURCE_REF")" && _g2="$(_gh_repo "$_ck" "$_cc" "$_cr")" && [[ "$_g1" == "$_g2" ]] && { SOURCE_KIND="$_ck"; SOURCE_CANONICAL="$_cc"; SOURCE_REF="$_cr"; }; } || true
fi; fi; fi; fi; fi; fi; fi
EVIDENCE_PLUGIN_ID="$matched_name"; EVIDENCE_READABLE_NAME="$manifest_name"
if [[ "$_is_sm" == true ]]; then
if [[ "$SOURCE_KIND" == directory && "$SOURCE_CANONICAL" == directory:* ]] && _has_dir_spec "${SOURCE_CANONICAL#directory:}" "$_v" "$matched_name" "$SOURCE_REF"; then LOCATOR_KIND=directory; LOCATOR_MARKETPLACE_ROOT="${SOURCE_CANONICAL#directory:}"; else LOCATOR_KIND=installed; LOCATOR_COPILOT_HOME="$copilot_home"; LOCATOR_MARKETPLACE_KEY=copilot-extensions; LOCATOR_DECLARED_IN=(user); fi
else LOCATOR_KIND=directory; fi
            EVIDENCE_FOUND=true
            return 0
        done
        [[ "$cursor" != / ]] || break
        canonical_path_into cursor "$cursor/.." || return
    done
    return 0
}

NS_MARKETPLACE_ID=""
NS_FINGERPRINT=""
NS_GENERATION=""

validate_namespace_receipt() {
    local receipt_path="$1" durable_home="$2" actual document cell_root marketplaces_root canonical_receipt
    local lexical_marketplaces lexical_cell
    local schema version receipt_id generation state source_prefix fingerprint slug receipt_marketplace_id
    is_absolute "$receipt_path" || fail "The namespace receipt pointer must be absolute."
    lexical_marketplaces="$durable_home/marketplaces"
    [[ ! -L "$lexical_marketplaces" ]] ||
        fail "The marketplaces root may not be a symbolic link or reparse point."
    canonical_path_into marketplaces_root "$lexical_marketplaces" || return
    parent_paths_equal "$marketplaces_root" "$durable_home" ||
        fail "The marketplaces root escapes the durable installation home."
    dirname_into lexical_cell "$receipt_path" || return
    [[ ! -L "$lexical_cell" ]] ||
        fail "The marketplace cell root may not be a symbolic link or reparse point."
    canonical_path_into cell_root "$lexical_cell" || return
    parent_paths_equal "$cell_root" "$marketplaces_root" ||
        fail "Namespace receipt '$receipt_path' is outside the durable marketplaces root."
    [[ ! -L "$receipt_path" ]] ||
        fail "namespace.json may not be a symbolic link or reparse point."
    canonical_path_into actual "$receipt_path" true || return
    parent_paths_equal "$actual" "$cell_root" ||
        fail "namespace.json escapes its canonical marketplace cell."
    basename_into receipt_id "$cell_root" || return
    [[ ! -L "$cell_root/namespace.json" ]] ||
        fail "namespace.json may not be a symbolic link or reparse point."
    canonical_path_into canonical_receipt "$cell_root/namespace.json" || return
    paths_equal "$actual" "$canonical_receipt" ||
        fail "namespace.json is not at its exact canonical receipt location '$canonical_receipt'."
    capture_json_for_validation document "$actual" "namespace.json"
    json_optional_string_into schema "$document" schema
    version="$(json_optional_path "$document" version)"
    assert_json_type "$document" schema string "namespace.json schema"
    assert_json_type "$document" version number "namespace.json version"
    [[ "$schema" == copilot-extensions.marketplace-namespace && "$version" == 1 ]] ||
        fail "Namespace receipt '$actual' has an unsupported schema or version."
    json_optional_string_into receipt_marketplace_id "$document" marketplaceId
    [[ "$receipt_marketplace_id" == "$receipt_id" ]] ||
        fail "Namespace receipt '$actual' does not match its cell directory."
    matches "$receipt_id" '^(.+)--[0-9a-f]{16}$' ||
        fail "Invalid source-derived marketplace id '$receipt_id'."
    slug="${BASH_REMATCH[1]}"
    generation="$(json_optional_path "$document" generation)"
    json_optional_string_into state "$document" state
    assert_json_type "$document" generation number "namespace.json generation"
    assert_json_type "$document" state string "namespace.json state"
    assert_receipt_generation "$generation" "namespace.json generation"
    assert_receipt_state "$state" "namespace.json state"
    source_prefix=source
    normalize_source "$document" "$source_prefix" "" true
    derive_identity "$slug"
    [[ "$MARKETPLACE_ID" == "$receipt_id" ]] ||
        fail "Namespace receipt '$actual' id does not match its normalized source."
    json_optional_string_into fingerprint "$document" "$(path_join source fingerprint)"
    [[ "$fingerprint" == "$SOURCE_FINGERPRINT" ]] ||
        fail "Namespace receipt '$actual' fingerprint does not match its normalized source."
    NS_MARKETPLACE_ID="$receipt_id"
    NS_FINGERPRINT="$SOURCE_FINGERPRINT"
    NS_GENERATION="$generation"
}

resolve_relative_root() {
    local plugin_root="$1" relative="$2" name="$3" resolved segments
    [[ -n "${relative//[[:space:]]/}" ]] || fail "roots.$name must be a non-empty relative path."
    ! is_absolute "$relative" || fail "roots.$name must be a non-empty relative path."
    segments="/${relative//\\//}/"
    [[ "$segments" != */../* && "$segments" != */./* ]] ||
        fail "roots.$name may not escape or use dot segments."
    canonical_path_into resolved "$plugin_root/$relative" || return
    path_is_within "$resolved" "$plugin_root" || fail "roots.$name escapes pluginRoot."
    printf '%s' "$resolved"
}

CONTEXT_JSON=""
CTX_MARKETPLACE_ID=""
CTX_PLUGIN_ID=""
CTX_PAYLOAD_ROOT=""
CTX_CELL_ROOT=""
CTX_PLUGIN_ROOT=""
CTX_VERSIONS_ROOT=""
CTX_SNAPSHOTS_ROOT=""
CTX_NAMESPACE_RECEIPT=""
CTX_INSTALL_RECEIPT=""
CTX_NAMESPACE_GENERATION=""
CTX_INSTALL_GENERATION=""
CTX_INSTALL_STATE=""
CTX_SOURCE_KIND=""
CTX_SOURCE_CANONICAL=""
CTX_SOURCE_REF=""
CTX_SOURCE_FINGERPRINT=""

validate_context_receipt() {
    local receipt_path="$1" durable_home="$2" expected_marketplace="$3" expected_plugin="$4"
    local expected_payload="$5" expected_cell="$6"
    local actual document schema version marketplace_id plugin_id cell_root plugin_root canonical_receipt
    local marketplaces_root plugins_root lexical_marketplaces lexical_cell lexical_plugins lexical_plugin
    local receipt_plugin_root generation state namespace_path payload_root payload_version payload_origin
    local roots_json="" name value resolved delimiter="" inherited_payload namespace_receipt
    local versions_root="" snapshots_root=""
    local payload_origin_receipt payload_origin_receipt_type
    is_absolute "$receipt_path" || fail "The installation-context receipt pointer must be absolute."
    [[ -z "$expected_payload" ]] || is_absolute "$expected_payload" ||
        fail "expected payload root must be absolute."
    [[ -z "$expected_cell" ]] || is_absolute "$expected_cell" ||
        fail "expected cell root must be absolute."
    [[ ! -L "$receipt_path" ]] ||
        fail "install.json may not be a symbolic link or reparse point."
    canonical_path_into actual "$receipt_path" true || return
    capture_json_for_validation document "$actual" "install.json"
    json_optional_string_into schema "$document" schema
    version="$(json_optional_path "$document" version)"
    assert_json_type "$document" schema string "install.json schema"
    assert_json_type "$document" version number "install.json version"
    [[ "$schema" == copilot-extensions.plugin-installation && "$version" == 1 ]] ||
        fail "install.json has an unsupported schema or version."
    json_optional_string_into marketplace_id "$document" marketplaceId
    json_optional_string_into plugin_id "$document" pluginId
    [[ -n "$marketplace_id" && -n "$plugin_id" ]] || fail "install.json identity is incomplete."
    matches "$marketplace_id" '^[a-z0-9]+(-[a-z0-9]+)*--[0-9a-f]{16}$' ||
        fail "Invalid source-derived marketplace id '$marketplace_id'."
    assert_plugin_id "$plugin_id"
    lexical_marketplaces="$durable_home/marketplaces"
    [[ ! -L "$lexical_marketplaces" ]] ||
        fail "The marketplaces root may not be a symbolic link or reparse point."
    canonical_path_into marketplaces_root "$lexical_marketplaces" || return
    parent_paths_equal "$marketplaces_root" "$durable_home" ||
        fail "The marketplaces root escapes the durable installation home."
    lexical_cell="$marketplaces_root/$marketplace_id"
    [[ ! -L "$lexical_cell" ]] ||
        fail "The marketplace cell root may not be a symbolic link or reparse point."
    canonical_path_into cell_root "$lexical_cell" || return
    parent_paths_equal "$cell_root" "$marketplaces_root" ||
        fail "The marketplace cell root escapes the marketplaces root."
    lexical_plugins="$cell_root/plugins"
    [[ ! -L "$lexical_plugins" ]] ||
        fail "The cell plugins root may not be a symbolic link or reparse point."
    canonical_path_into plugins_root "$lexical_plugins" || return
    parent_paths_equal "$plugins_root" "$cell_root" ||
        fail "The cell plugins root escapes the marketplace cell."
    lexical_plugin="$plugins_root/$plugin_id"
    [[ ! -L "$lexical_plugin" ]] ||
        fail "The plugin root may not be a symbolic link or reparse point."
    canonical_path_into plugin_root "$lexical_plugin" || return
    parent_paths_equal "$plugin_root" "$plugins_root" ||
        fail "The plugin root escapes the cell plugins root."
    [[ ! -L "$plugin_root/install.json" ]] ||
        fail "install.json may not be a symbolic link or reparse point."
    canonical_path_into canonical_receipt "$plugin_root/install.json" || return
    paths_equal "$actual" "$canonical_receipt" ||
        fail "install.json is not at its exact canonical receipt location '$canonical_receipt'."
    json_optional_string_into receipt_plugin_root "$document" pluginRoot
    paths_equal "$receipt_plugin_root" "$plugin_root" ||
        fail "install.json pluginRoot does not match its canonical cell/plugin location."
    [[ -z "$expected_marketplace" || "$marketplace_id" == "$expected_marketplace" ]] ||
        fail "Expected marketplace '$expected_marketplace', receipt names '$marketplace_id'."
    [[ -z "$expected_plugin" || "$plugin_id" == "$expected_plugin" ]] ||
        fail "Expected plugin '$expected_plugin', receipt names '$plugin_id'."
    [[ -z "$expected_cell" ]] || paths_equal "$cell_root" "$expected_cell" ||
        fail "Expected cell '$expected_cell', receipt belongs to '$cell_root'."
    generation="$(json_optional_path "$document" generation)"
    json_optional_string_into state "$document" state
    assert_json_type "$document" generation number "install.json generation"
    assert_json_type "$document" state string "install.json state"
    assert_receipt_generation "$generation" "install.json generation"
    assert_receipt_state "$state" "install.json state"
    [[ ! -L "$cell_root/namespace.json" ]] ||
        fail "namespace.json may not be a symbolic link or reparse point."
    canonical_path_into namespace_path "$cell_root/namespace.json" || return
    json_optional_string_into namespace_receipt "$document" namespaceReceipt
    paths_equal "$namespace_receipt" "$namespace_path" ||
        fail "install.json namespaceReceipt is not the exact namespace receipt in the same cell."
    validate_namespace_receipt "$cell_root/namespace.json" "$durable_home"
    [[ "$NS_MARKETPLACE_ID" == "$marketplace_id" ]] ||
        fail "namespace.json marketplaceId does not match install.json."
    json_optional_string_into payload_root "$document" "$(path_join payload root)"
    is_absolute "$payload_root" || fail "payload.root must be absolute."
    json_optional_string_into payload_version "$document" "$(path_join payload version)"
    [[ -n "${payload_version//[[:space:]]/}" ]] || fail "payload.version must be a non-empty string."
    json_optional_string_into payload_origin "$document" "$(path_join payload origin)"
    case "$payload_origin" in installed|directory|staged|explicit) ;; *)
        fail "payload.origin must be installed, directory, staged, or explicit." ;;
    esac
    payload_origin_receipt_type="$(json_optional_type_path "$document" "$(path_join payload originReceipt)")"
    if [[ -n "$payload_origin_receipt_type" && "$payload_origin_receipt_type" != null ]]; then
        [[ "$payload_origin_receipt_type" == string ]] ||
            fail "payload.originReceipt must be a string."
        json_optional_string_into payload_origin_receipt "$document" "$(path_join payload originReceipt)"
        is_absolute "$payload_origin_receipt" ||
            fail "payload.originReceipt must be absolute."
    fi
    canonical_path_into payload_root "$payload_root" || return
    [[ -z "$expected_payload" ]] || paths_equal "$payload_root" "$expected_payload" ||
        fail "Expected payload '$expected_payload', receipt names '$payload_root'."
    inherited_payload="${COPILOT_PLUGIN_ROOT:-}"
    if [[ -n "$inherited_payload" ]]; then
        is_absolute "$inherited_payload" || fail "COPILOT_PLUGIN_ROOT must be absolute."
        paths_equal "$payload_root" "$inherited_payload" ||
            fail "COPILOT_PLUGIN_ROOT conflicts with the validated payload root."
    fi
    for name in versions snapshots state run logs cache launchers; do
        json_optional_string_into value "$document" "$(path_join roots "$name")"
        path_output_into resolved resolve_relative_root "$plugin_root" "$value" "$name" || return
        if [[ "$name" == versions ]]; then
            versions_root="$resolved"
        fi
        if [[ "$name" == snapshots ]]; then
            snapshots_root="$resolved"
        fi
        roots_json+="$delimiter$(json_quote "${name}Root"):$(
            json_quote "$resolved"
        )"
        delimiter=,
    done
    local repos_root
    canonical_path_into repos_root "$cell_root/repos" || return
    CONTEXT_JSON="{
        \"action\":\"validate\",
        \"marketplaceId\":$(json_quote "$marketplace_id"),
        \"marketplaceSlot\":$(json_quote "$marketplace_id"),
        \"sourceFingerprint\":$(json_quote "$NS_FINGERPRINT"),
        \"source\":{
            \"kind\":$(json_quote "$SOURCE_KIND"),
            \"canonical\":$(json_quote "$SOURCE_CANONICAL"),
            \"ref\":$(json_quote "$SOURCE_REF")
        },
        \"pluginId\":$(json_quote "$plugin_id"),
        \"payloadRoot\":$(json_quote "$payload_root"),
        \"cellRoot\":$(json_quote "$cell_root"),
        \"pluginRoot\":$(json_quote "$plugin_root"),
        $roots_json,
        \"reposRoot\":$(json_quote "$repos_root"),
        \"namespaceReceipt\":$(json_quote "$namespace_path"),
        \"installReceipt\":$(json_quote "$actual"),
        \"namespaceGeneration\":$NS_GENERATION,
        \"generation\":$generation,
        \"state\":$(json_quote "$state")
    }"
    CTX_MARKETPLACE_ID="$marketplace_id"
    CTX_PLUGIN_ID="$plugin_id"
    CTX_PAYLOAD_ROOT="$payload_root"
    CTX_CELL_ROOT="$cell_root"
    CTX_PLUGIN_ROOT="$plugin_root"
    CTX_VERSIONS_ROOT="$versions_root"
    CTX_SNAPSHOTS_ROOT="$snapshots_root"
    CTX_NAMESPACE_RECEIPT="$namespace_path"
    CTX_INSTALL_RECEIPT="$actual"
    CTX_NAMESPACE_GENERATION="$NS_GENERATION"
    CTX_INSTALL_GENERATION="$generation"
    CTX_INSTALL_STATE="$state"
    CTX_SOURCE_KIND="$SOURCE_KIND"
    CTX_SOURCE_CANONICAL="$SOURCE_CANONICAL"
    CTX_SOURCE_REF="$SOURCE_REF"
    CTX_SOURCE_FINGERPRINT="$NS_FINGERPRINT"
}

locator_matches_namespace() {
    local namespace_file="$1" locator_kind="$2" count kind key copilot_home marketplace_root
    if [[ "$(json_optional_type_path "$namespace_file" locators)" == array ]]; then
        count="$(json_length_path "$namespace_file" locators)"
    else
        count=0
    fi
    for ((locator_index = 0; locator_index < count; locator_index++)); do
        json_optional_string_into kind "$namespace_file" "$(path_join "$(path_join locators "$locator_index")" kind)"
        [[ "$kind" == "$locator_kind" ]] || continue
        if [[ "$kind" == installed ]]; then
            json_optional_string_into key "$namespace_file" "$(path_join "$(path_join locators "$locator_index")" marketplaceKey)"
            [[ "$key" == "$LOCATOR_MARKETPLACE_KEY" ]] ||
                continue
            json_optional_string_into copilot_home "$namespace_file" "$(path_join "$(path_join locators "$locator_index")" copilotHome)"
            paths_equal \
                "$copilot_home" \
                "$LOCATOR_COPILOT_HOME" && return 0
        elif [[ "$kind" == directory ]]; then
            json_optional_string_into marketplace_root "$namespace_file" "$(path_join "$(path_join locators "$locator_index")" marketplaceRoot)"
            paths_equal \
                "$marketplace_root" \
                "$LOCATOR_MARKETPLACE_ROOT" && return 0
        fi
    done
    return 1
}

EXISTING_JSON="[]"

find_existing_source() {
    local durable_home="$1" desired_fingerprint="$2" desired_id="$3" marketplaces
    local cell receipt same_id locator_match delimiter="" entries="" receipt_id receipt_fingerprint cell_name
    local saved_kind="$SOURCE_KIND" saved_canonical="$SOURCE_CANONICAL" saved_ref="$SOURCE_REF"
    local saved_record="$SOURCE_RECORD" saved_sha="$SOURCE_SHA256" saved_fingerprint="$SOURCE_FINGERPRINT"
    local saved_marketplace_id="$MARKETPLACE_ID"
    marketplaces="$durable_home/marketplaces"
    [[ -d "$marketplaces" ]] || { EXISTING_JSON="[]"; return; }
    shopt -s nullglob
    for cell in "$marketplaces"/*; do
        [[ -d "$cell" && -f "$cell/namespace.json" ]] || continue
        receipt="$cell/namespace.json"
        validate_namespace_receipt "$receipt" "$durable_home"
        receipt_id="$NS_MARKETPLACE_ID"
        receipt_fingerprint="$NS_FINGERPRINT"
        basename_into cell_name "$cell" || return
        if [[ "$cell_name" == "$desired_id" && "$receipt_fingerprint" != "$desired_fingerprint" ]]; then
            fail "Marketplace id '$desired_id' is already occupied by a different full source fingerprint."
        fi
        [[ "$receipt_fingerprint" == "$desired_fingerprint" ]] || continue
        same_id=false
        [[ "$receipt_id" == "$desired_id" ]] && same_id=true
        locator_match=false
        if [[ -z "$LOCATOR_KIND" ]]; then
            locator_match=true
        elif locator_matches_namespace "$receipt" "$LOCATOR_KIND"; then
            locator_match=true
        fi
        canonical_path_into receipt "$receipt" true || return
        entries+="$delimiter{
            \"marketplaceId\":$(json_quote "$receipt_id"),
            \"namespaceReceipt\":$(json_quote "$receipt"),
            \"sameId\":$same_id,
            \"locatorMatch\":$locator_match
        }"
        delimiter=,
    done
    shopt -u nullglob
    EXISTING_JSON="[$entries]"
    SOURCE_KIND="$saved_kind"
    SOURCE_CANONICAL="$saved_canonical"
    SOURCE_REF="$saved_ref"
    SOURCE_RECORD="$saved_record"
    SOURCE_SHA256="$saved_sha"
    SOURCE_FINGERPRINT="$saved_fingerprint"
    MARKETPLACE_ID="$saved_marketplace_id"
}

assert_expected_generation() {
    local actual="$1" expected="$2" receipt_name="$3"
    [[ "$expected" =~ ^[0-9]+$ ]] ||
        fail "Expected $receipt_name generation must be a non-negative integer."
    [[ "$actual" == "$expected" ]] ||
        fail "$receipt_name generation changed: expected $expected, found $actual; restart installation-context resolution."
}

emit_receipt_locator() {
    local namespace="$1" index="$2" base kind declared_count declared_index delimiter="" value
    base="$(path_join locators "$index")"
    json_optional_string_into kind "$namespace" "$(path_join "$base" kind)"
    if [[ "$kind" == installed ]]; then
        json_optional_string_into value "$namespace" "$(path_join "$base" copilotHome)"
        printf '{"kind":"installed","copilotHome":%s,' "$(json_quote "$value")"
        json_optional_string_into value "$namespace" "$(path_join "$base" marketplaceKey)"
        printf '"marketplaceKey":%s,"declaredIn":[' "$(json_quote "$value")"
        if [[ "$(json_optional_type_path "$namespace" "$(path_join "$base" declaredIn)")" == array ]]; then
            declared_count="$(json_length_path "$namespace" "$(path_join "$base" declaredIn)")"
        else
            declared_count=0
        fi
        for ((declared_index = 0; declared_index < declared_count; declared_index++)); do
            json_optional_string_into value "$namespace" \
                "$(path_join "$(path_join "$base" declaredIn)" "$declared_index")"
            printf '%s%s' "$delimiter" "$(json_quote "$value")"
            delimiter=,
        done
        printf ']}'
    elif [[ "$kind" == directory ]]; then
        json_optional_string_into value "$namespace" "$(path_join "$base" marketplaceRoot)"
        printf '{"kind":"directory","marketplaceRoot":%s}' "$(json_quote "$value")"
    else
        fail "Unsupported marketplace locator kind '$kind' in namespace.json."
    fi
}

namespace_locators_json() {
    local namespace="${1-}" append_locator="$2" count=0 start=0 index delimiter="" total
    if [[ -n "$namespace" ]]; then
        if [[ "$(json_optional_type_path "$namespace" locators)" == array ]]; then
            count="$(json_length_path "$namespace" locators)"
        else
            fail "namespace.json locators must be an array."
        fi
    fi
    total=$((count + append_locator))
    ((total <= 16)) || start=$((total - 16))
    printf '['
    for ((index = start; index < count; index++)); do
        printf '%s' "$delimiter"
        emit_receipt_locator "$namespace" "$index"
        delimiter=,
    done
    if ((append_locator == 1)); then
        printf '%s' "$delimiter"
        emit_locator
    fi
    printf ']'
}

stamp_context() {
    local cell_root plugin_root namespace install genesis_lock install_lock now
    local existing_namespace="" existing_install="" namespace_generation=0 install_generation=0
    local namespace_state_existing="" install_state_existing="" namespace_changed=false install_changed=false
    local append_locator=0 locators_json created_at namespace_json install_json roots_json
    local current_payload_root="" current_payload_version="" current_payload_origin=""
    local current_origin_receipt="" current_origin_type="" origin_receipt_json=""
    local name root_value delimiter="" expected_root current_root

    [[ -n "$PAYLOAD_VERSION" ]] || fail "stamp requires --payload-version."
    case "$PAYLOAD_ORIGIN" in installed|directory|staged|explicit) ;; *)
        fail "payload origin must be installed, directory, staged, or explicit." ;;
    esac
    assert_receipt_state "$NAMESPACE_STATE" "namespace.json state"
    assert_receipt_state "$INSTALL_STATE" "install.json state"
    normalize_expected_generation_into EXPECTED_NAMESPACE_GENERATION \
        "$EXPECTED_NAMESPACE_GENERATION" namespace.json
    normalize_expected_generation_into EXPECTED_INSTALL_GENERATION \
        "$EXPECTED_INSTALL_GENERATION" install.json
    if [[ -n "$PAYLOAD_ORIGIN_RECEIPT" ]]; then
        is_absolute "$PAYLOAD_ORIGIN_RECEIPT" || fail "payload origin receipt must be absolute."
        canonical_path_into PAYLOAD_ORIGIN_RECEIPT "$PAYLOAD_ORIGIN_RECEIPT" true || return
        origin_receipt_json=",\"originReceipt\":$(json_quote "$PAYLOAD_ORIGIN_RECEIPT")"
    fi

    canonical_path_into cell_root "$DURABLE_HOME/marketplaces/$MARKETPLACE_ID" || return
    canonical_path_into plugin_root "$cell_root/plugins/$EVIDENCE_PLUGIN_ID" || return
    namespace="$cell_root/namespace.json"
    install="$plugin_root/install.json"
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$MARKETPLACE_ID.genesis"
    install_lock="$cell_root/.locks/$EVIDENCE_PLUGIN_ID.install.lock"

    acquire_lock "$genesis_lock" genesis "$MARKETPLACE_ID"
    if [[ -f "$namespace" ]]; then
        validate_namespace_receipt "$namespace" "$DURABLE_HOME"
        existing_namespace="$namespace"
        namespace_generation="$NS_GENERATION"
        json_optional_string_into namespace_state_existing "$namespace" state
    fi
    assert_expected_generation "$namespace_generation" "$EXPECTED_NAMESPACE_GENERATION" "namespace.json"
    if [[ -n "$LOCATOR_KIND" && -n "$existing_namespace" ]] &&
        ! locator_matches_namespace "$namespace" "$LOCATOR_KIND"; then
        append_locator=1
    elif [[ -n "$LOCATOR_KIND" && -z "$existing_namespace" ]]; then
        append_locator=1
    fi
    locators_json="$(namespace_locators_json "$existing_namespace" "$append_locator")"
    if [[ -z "$existing_namespace" || "$namespace_state_existing" != "$NAMESPACE_STATE" || "$append_locator" == 1 ]]; then
        now="$(utc_now)"
        created_at="$now"
        if [[ -n "$existing_namespace" ]]; then
            json_optional_string_into created_at "$namespace" createdAt "$now"
        fi
        [[ "$namespace_generation" != 9223372036854775807 ]] ||
            fail "namespace.json generation cannot be incremented; explicit repair is required."
        namespace_generation=$((namespace_generation + 1))
        namespace_json="{
  \"schema\":\"copilot-extensions.marketplace-namespace\",
  \"version\":1,
  \"marketplaceId\":$(json_quote "$MARKETPLACE_ID"),
  \"source\":{
    \"kind\":$(json_quote "$SOURCE_KIND"),
    \"canonical\":$(json_quote "$SOURCE_CANONICAL"),
    \"ref\":$(json_quote "$SOURCE_REF"),
    \"fingerprint\":$(json_quote "$SOURCE_FINGERPRINT")
  },
  \"locators\":$locators_json,
  \"generation\":$namespace_generation,
  \"state\":$(json_quote "$NAMESPACE_STATE"),
  \"createdAt\":$(json_quote "$created_at"),
  \"updatedAt\":$(json_quote "$now")
}"
        atomic_write_json "$namespace" "$namespace_json"
        namespace_changed=true
    fi
    release_lock

    acquire_lock "$install_lock" install "$MARKETPLACE_ID" "$EVIDENCE_PLUGIN_ID"
    if [[ -f "$install" ]]; then
        COPILOT_PLUGIN_ROOT="" validate_context_receipt \
            "$install" "$DURABLE_HOME" "$MARKETPLACE_ID" "$EVIDENCE_PLUGIN_ID" "" "$cell_root"
        existing_install="$install"
        install_generation="$(json_optional_path "$install" generation)"
        json_optional_string_into install_state_existing "$install" state
        json_optional_string_into current_payload_root "$install" "$(path_join payload root)"
        canonical_path_into current_payload_root "$current_payload_root" || return
        json_optional_string_into current_payload_version "$install" "$(path_join payload version)"
        json_optional_string_into current_payload_origin "$install" "$(path_join payload origin)"
        current_origin_type="$(json_optional_type_path "$install" "$(path_join payload originReceipt)")"
        if [[ "$current_origin_type" == string ]]; then
            json_optional_string_into current_origin_receipt "$install" "$(path_join payload originReceipt)"
        fi
    fi
    assert_expected_generation "$install_generation" "$EXPECTED_INSTALL_GENERATION" "install.json"
    if [[ -z "$existing_install" ]] ||
        ! paths_equal "$current_payload_root" "$PAYLOAD_ROOT" ||
        [[ "$current_payload_version" != "$PAYLOAD_VERSION" ||
           "$current_payload_origin" != "$PAYLOAD_ORIGIN" ||
           "$current_origin_receipt" != "$PAYLOAD_ORIGIN_RECEIPT" ||
           "$install_state_existing" != "$INSTALL_STATE" ]]; then
        now="$(utc_now)"
        created_at="$now"
        if [[ -n "$existing_install" ]]; then
            json_optional_string_into created_at "$install" createdAt "$now"
        fi
        [[ "$install_generation" != 9223372036854775807 ]] ||
            fail "install.json generation cannot be incremented; explicit repair is required."
        install_generation=$((install_generation + 1))
        if [[ -n "$existing_install" ]]; then
            for name in versions snapshots state run logs cache launchers; do
                json_optional_string_into root_value "$install" "$(path_join roots "$name")"
                roots_json+="$delimiter$(json_quote "$name"):$(json_quote "$root_value")"
                delimiter=,
            done
        else
            for name in versions snapshots state run logs cache launchers; do
                roots_json+="$delimiter$(json_quote "$name"):$(json_quote "$name")"
                delimiter=,
            done
        fi
        canonical_path_into namespace "$namespace" || return
        install_json="{
  \"schema\":\"copilot-extensions.plugin-installation\",
  \"version\":1,
  \"marketplaceId\":$(json_quote "$MARKETPLACE_ID"),
  \"pluginId\":$(json_quote "$EVIDENCE_PLUGIN_ID"),
  \"pluginRoot\":$(json_quote "$plugin_root"),
  \"namespaceReceipt\":$(json_quote "$namespace"),
  \"payload\":{
    \"root\":$(json_quote "$PAYLOAD_ROOT"),
    \"version\":$(json_quote "$PAYLOAD_VERSION"),
    \"origin\":$(json_quote "$PAYLOAD_ORIGIN")$origin_receipt_json
  },
  \"roots\":{$roots_json},
  \"generation\":$install_generation,
  \"state\":$(json_quote "$INSTALL_STATE"),
  \"createdAt\":$(json_quote "$created_at"),
  \"updatedAt\":$(json_quote "$now")
}"
        atomic_write_json "$install" "$install_json"
        install_changed=true
    fi
    release_lock

    validate_context_receipt "$install" "$DURABLE_HOME" "$MARKETPLACE_ID" \
        "$EVIDENCE_PLUGIN_ID" "$PAYLOAD_ROOT" "$cell_root"
    CONTEXT_JSON="${CONTEXT_JSON/\"action\":\"validate\"/\"action\":\"stamp\"}"
    CONTEXT_JSON="${CONTEXT_JSON%\}},\"namespaceChanged\":$namespace_changed,\"installChanged\":$install_changed,\"operative\":false}"
    printf '%s\n' "$CONTEXT_JSON"
}

assert_snapshot_id() {
    local value="$1" basename
    matches "$value" '^[A-Za-z0-9]([A-Za-z0-9._+-]*[A-Za-z0-9])?$' &&
        [[ "$value" != . && "$value" != .. ]] ||
        fail "Invalid filesystem-safe snapshot id '$value'."
    basename="${value%%.*}"
    basename="$(uppercase "$basename")"
    case "$basename" in
        CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])
            fail "Invalid filesystem-safe snapshot id '$value'." ;;
    esac
}

assert_runtime_version() {
    local value="$1" basename
    (( $(utf8_length "$value") <= 128 )) ||
        fail "Runtime version exceeds the portable 128-character limit."
    matches "$value" '^[A-Za-z0-9]([A-Za-z0-9._+-]*[A-Za-z0-9])?$' &&
        [[ "$value" != . && "$value" != .. ]] ||
        fail "Invalid filesystem-safe runtime version '$value'."
    basename="${value%%.*}"
    basename="$(uppercase "$basename")"
    case "$basename" in
        CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])
            fail "Invalid filesystem-safe runtime version '$value'." ;;
    esac
}

PAYLOAD_IDENTITY_ROOT=""
PAYLOAD_IDENTITY_VERSION=""
PAYLOAD_IDENTITY_ORIGIN=""
PAYLOAD_IDENTITY_ORIGIN_RECEIPT=""
PAYLOAD_IDENTITY_JSON=""

load_payload_identity() {
    local install="$1" origin_type origin_json=null
    json_optional_string_into PAYLOAD_IDENTITY_ROOT "$install" "$(path_join payload root)"
    is_absolute "$PAYLOAD_IDENTITY_ROOT" || fail "payload.root must be absolute."
    canonical_path_into PAYLOAD_IDENTITY_ROOT "$PAYLOAD_IDENTITY_ROOT" || return
    json_optional_string_into PAYLOAD_IDENTITY_VERSION "$install" "$(path_join payload version)"
    [[ -n "${PAYLOAD_IDENTITY_VERSION//[[:space:]]/}" ]] ||
        fail "payload.version must be a non-empty string."
    json_optional_string_into PAYLOAD_IDENTITY_ORIGIN "$install" "$(path_join payload origin)"
    case "$PAYLOAD_IDENTITY_ORIGIN" in installed|directory|staged|explicit) ;; *)
        fail "payload.origin must be installed, directory, staged, or explicit." ;;
    esac
    PAYLOAD_IDENTITY_ORIGIN_RECEIPT=""
    origin_type="$(json_optional_type_path "$install" "$(path_join payload originReceipt)")"
    if [[ -n "$origin_type" && "$origin_type" != null ]]; then
        [[ "$origin_type" == string ]] || fail "payload.originReceipt must be a string."
        json_optional_string_into PAYLOAD_IDENTITY_ORIGIN_RECEIPT "$install" "$(path_join payload originReceipt)"
        is_absolute "$PAYLOAD_IDENTITY_ORIGIN_RECEIPT" ||
            fail "payload.originReceipt must be absolute."
        canonical_path_into PAYLOAD_IDENTITY_ORIGIN_RECEIPT "$PAYLOAD_IDENTITY_ORIGIN_RECEIPT" || return
        origin_json="$(json_quote "$PAYLOAD_IDENTITY_ORIGIN_RECEIPT")"
    fi
    PAYLOAD_IDENTITY_JSON="{
        \"root\":$(json_quote "$PAYLOAD_IDENTITY_ROOT"),
        \"version\":$(json_quote "$PAYLOAD_IDENTITY_VERSION"),
        \"origin\":$(json_quote "$PAYLOAD_IDENTITY_ORIGIN"),
        \"originReceipt\":$origin_json
    }"
}

SNAPSHOT_ROOT=""
SNAPSHOT_PROVENANCE=""
SNAPSHOT_JSON=""
SNAPSHOT_MARKETPLACE_ID=""
SNAPSHOT_PLUGIN_ID=""
SNAPSHOT_SOURCE_FINGERPRINT=""
SNAPSHOT_NAMESPACE_RECEIPT=""
SNAPSHOT_INSTALL_RECEIPT=""
SNAPSHOT_NAMESPACE_GENERATION=""
SNAPSHOT_INSTALL_GENERATION=""

resolve_snapshot_paths() {
    local snapshots_root="$1" snapshot_id="$2" lexical_root lexical_provenance
    local entries=() entry entry_name materialized=false
    assert_snapshot_id "$snapshot_id"
    lexical_root="$snapshots_root/$snapshot_id"
    [[ ! -L "$lexical_root" ]] ||
        fail "Snapshot root may not be a symbolic link or reparse point."
    [[ -d "$lexical_root" ]] ||
        fail "Snapshot root must be an existing materialized directory."
    canonical_path_into SNAPSHOT_ROOT "$lexical_root" true || return
    parent_paths_equal "$SNAPSHOT_ROOT" "$snapshots_root" ||
        fail "Snapshot root must be one direct child of snapshotsRoot."
    basename_into entry_name "$SNAPSHOT_ROOT" || return
    [[ "$entry_name" == "$snapshot_id" ]] ||
        fail "Snapshot root does not retain the requested snapshot id."
    shopt -s nullglob dotglob
    entries=("$SNAPSHOT_ROOT"/*)
    shopt -u nullglob dotglob
    for entry in ${entries[@]+"${entries[@]}"}; do
        basename_into entry_name "$entry" || return
        if [[ "$entry_name" != snapshot-provenance.json ]]; then
            materialized=true
            break
        fi
    done
    [[ "$materialized" == true ]] ||
        fail "Snapshot root must contain materialized payload content."
    lexical_provenance="$SNAPSHOT_ROOT/snapshot-provenance.json"
    [[ ! -L "$lexical_provenance" ]] ||
        fail "Snapshot provenance may not be a symbolic link or reparse point."
    canonical_path_into SNAPSHOT_PROVENANCE "$lexical_provenance" || return
    path_is_within "$SNAPSHOT_PROVENANCE" "$snapshots_root" ||
        fail "Snapshot provenance path escapes snapshotsRoot."
}

validate_snapshot_provenance() {
    local context="$1" durable_home="$2" expected_marketplace="$3" expected_plugin="$4"
    local snapshot_id="$5" require_current_receipts="${6:-true}"
    local expected_payload_root="${7:-}" expected_payload_version="${8:-}"
    local provenance actual_provenance schema version marketplace_id plugin_id source_prefix
    local fingerprint snapshot_recorded_id snapshot_recorded_root namespace_path install_path
    local namespace_generation install_generation namespace_state created_at created_epoch
    local payload_root payload_version payload_origin payload_origin_type payload_origin_receipt=""
    local payload_origin_receipt_json=null current_source_kind current_source_canonical
    local current_source_ref current_source_fingerprint readable_name

    [[ -n "$context" ]] || fail "snapshot-validate requires --context."
    [[ -n "$expected_marketplace" ]] ||
        fail "snapshot-validate requires --expected-marketplace-id."
    [[ -n "$expected_plugin" ]] ||
        fail "snapshot-validate requires --expected-plugin-id."
    [[ -n "$snapshot_id" ]] || fail "snapshot-validate requires --snapshot-id."
    assert_snapshot_id "$snapshot_id"
    if [[ -n "$expected_payload_root" ]]; then
        is_absolute "$expected_payload_root" ||
            fail "Expected snapshot payload root must be absolute."
        canonical_path_into expected_payload_root "$expected_payload_root" || return
    fi
    if [[ -n "$expected_payload_version" ]]; then
        [[ -n "${expected_payload_version//[[:space:]]/}" ]] ||
            fail "Expected snapshot payload version must be a non-empty string."
    fi
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" "" ""
    resolve_snapshot_paths "$CTX_SNAPSHOTS_ROOT" "$snapshot_id"
    canonical_path_into actual_provenance "$SNAPSHOT_PROVENANCE" true || return
    paths_equal "$actual_provenance" "$SNAPSHOT_PROVENANCE" ||
        fail "Snapshot provenance is not at its exact canonical location '$SNAPSHOT_PROVENANCE'."
    capture_json_for_validation provenance "$actual_provenance" "Snapshot provenance"
    [[ "$(json_type_path "$provenance" "")" == object ]] ||
        fail "Snapshot provenance must be a JSON object."
    json_optional_string_into schema "$provenance" schema
    version="$(json_optional_path "$provenance" version)"
    assert_json_type "$provenance" schema string "snapshot provenance schema"
    assert_json_type "$provenance" version number "snapshot provenance version"
    [[ "$schema" == copilot-extensions.snapshot-provenance && "$version" == 1 ]] ||
        fail "Snapshot provenance has an unsupported schema or version."
    json_optional_string_into marketplace_id "$provenance" marketplaceId
    json_optional_string_into plugin_id "$provenance" pluginId
    [[ "$marketplace_id" == "$expected_marketplace" ]] ||
        fail "Expected marketplace '$expected_marketplace', snapshot provenance names '$marketplace_id'."
    [[ "$plugin_id" == "$expected_plugin" ]] ||
        fail "Expected plugin '$expected_plugin', snapshot provenance names '$plugin_id'."

    current_source_kind="$CTX_SOURCE_KIND"
    current_source_canonical="$CTX_SOURCE_CANONICAL"
    current_source_ref="$CTX_SOURCE_REF"
    current_source_fingerprint="$CTX_SOURCE_FINGERPRINT"
    source_prefix=source
    [[ "$(json_type_path "$provenance" "$source_prefix")" == object ]] ||
        fail "Snapshot provenance source is missing."
    normalize_source "$provenance" "$source_prefix" "" true
    readable_name="${marketplace_id%--*}"
    derive_identity "$readable_name"
    json_optional_string_into fingerprint "$provenance" "$(path_join source fingerprint)"
    [[ "$MARKETPLACE_ID" == "$marketplace_id" ]] ||
        fail "Snapshot provenance marketplaceId does not match its normalized source."
    [[ "$SOURCE_FINGERPRINT" == "$fingerprint" ]] ||
        fail "Snapshot provenance fingerprint does not match its normalized source."
    [[ "$fingerprint" == "$current_source_fingerprint" &&
       "$SOURCE_KIND" == "$current_source_kind" &&
       "$SOURCE_CANONICAL" == "$current_source_canonical" &&
       "$SOURCE_REF" == "$current_source_ref" ]] ||
        fail "Snapshot provenance source does not match the canonical namespace receipt."

    [[ "$(json_type_path "$provenance" snapshot)" == object ]] ||
        fail "Snapshot provenance snapshot identity is missing."
    json_optional_string_into snapshot_recorded_id "$provenance" "$(path_join snapshot id)"
    [[ "$snapshot_recorded_id" == "$snapshot_id" ]] ||
        fail "Snapshot provenance id does not match its canonical snapshot directory."
    json_optional_string_into snapshot_recorded_root "$provenance" "$(path_join snapshot root)"
    is_absolute "$snapshot_recorded_root" ||
        fail "Snapshot provenance snapshot.root must be absolute."
    paths_equal "$snapshot_recorded_root" "$SNAPSHOT_ROOT" ||
        fail "Snapshot provenance snapshot.root is not its exact canonical location."

    [[ "$(json_type_path "$provenance" namespaceReceipt)" == object &&
       "$(json_type_path "$provenance" installReceipt)" == object ]] ||
        fail "Snapshot provenance receipt references are missing."
    json_optional_string_into namespace_path "$provenance" "$(path_join namespaceReceipt path)"
    json_optional_string_into install_path "$provenance" "$(path_join installReceipt path)"
    is_absolute "$namespace_path" && is_absolute "$install_path" ||
        fail "Snapshot provenance receipt paths must be absolute."
    paths_equal "$namespace_path" "$CTX_NAMESPACE_RECEIPT" ||
        fail "Snapshot provenance namespace receipt does not match the current context."
    paths_equal "$install_path" "$CTX_INSTALL_RECEIPT" ||
        fail "Snapshot provenance install receipt does not match the current context."
    namespace_generation="$(json_optional_path "$provenance" "$(path_join namespaceReceipt generation)")"
    install_generation="$(json_optional_path "$provenance" "$(path_join installReceipt generation)")"
    assert_json_type "$provenance" "$(path_join namespaceReceipt generation)" number \
        "snapshot provenance namespace generation"
    assert_json_type "$provenance" "$(path_join installReceipt generation)" number \
        "snapshot provenance install generation"
    assert_receipt_generation "$namespace_generation" "snapshot provenance namespace generation"
    assert_receipt_generation "$install_generation" "snapshot provenance install generation"
    if [[ "$require_current_receipts" == true ]]; then
        [[ "$namespace_generation" == "$CTX_NAMESPACE_GENERATION" ]] ||
            fail "Snapshot provenance namespace generation is stale; restart snapshot production."
        [[ "$install_generation" == "$CTX_INSTALL_GENERATION" ]] ||
            fail "Snapshot provenance install generation is stale; restart snapshot production."
    elif ((CTX_NAMESPACE_GENERATION < namespace_generation ||
           CTX_INSTALL_GENERATION < install_generation)); then
        fail "Current receipt generation predates the owned runtime slot."
    fi
    json_optional_string_into namespace_state "$CTX_NAMESPACE_RECEIPT" state
    if [[ "$require_current_receipts" == true ]]; then
        [[ "$namespace_state" == active && "$CTX_INSTALL_STATE" == active ]] ||
            fail "Snapshot provenance requires active namespace and install receipts."
    fi

    [[ "$(json_type_path "$provenance" payload)" == object ]] ||
        fail "Snapshot provenance payload identity is missing."
    json_optional_string_into payload_root "$provenance" "$(path_join payload root)"
    is_absolute "$payload_root" || fail "Snapshot provenance payload.root must be absolute."
    canonical_path_into payload_root "$payload_root" || return
    json_optional_string_into payload_version "$provenance" "$(path_join payload version)"
    [[ -n "${payload_version//[[:space:]]/}" ]] ||
        fail "Snapshot provenance payload.version must be a non-empty string."
    json_optional_string_into payload_origin "$provenance" "$(path_join payload origin)"
    case "$payload_origin" in installed|directory|staged|explicit) ;; *)
        fail "Snapshot provenance payload.origin is invalid." ;;
    esac
    payload_origin_type="$(json_optional_type_path "$provenance" "$(path_join payload originReceipt)")"
    [[ -n "$payload_origin_type" ]] ||
        fail "Snapshot provenance payload.originReceipt must be present."
    if [[ "$payload_origin_type" != null ]]; then
        [[ "$payload_origin_type" == string ]] ||
            fail "Snapshot provenance payload.originReceipt must be a string or null."
        json_optional_string_into payload_origin_receipt "$provenance" "$(path_join payload originReceipt)"
        is_absolute "$payload_origin_receipt" ||
            fail "Snapshot provenance payload.originReceipt must be absolute."
        canonical_path_into payload_origin_receipt "$payload_origin_receipt" || return
        payload_origin_receipt_json="$(json_quote "$payload_origin_receipt")"
    fi
    if [[ -n "$expected_payload_root" ]]; then
        paths_equal "$payload_root" "$expected_payload_root" ||
            fail "Expected snapshot payload root '$expected_payload_root', provenance names '$payload_root'."
    fi
    if [[ -n "$expected_payload_version" &&
          "$payload_version" != "$expected_payload_version" ]]; then
        fail "Expected snapshot payload version '$expected_payload_version', provenance names '$payload_version'."
    fi
    if [[ "$require_current_receipts" == true ]]; then
        load_payload_identity "$CTX_INSTALL_RECEIPT"
        [[ "$payload_root" == "$PAYLOAD_IDENTITY_ROOT" &&
           "$payload_version" == "$PAYLOAD_IDENTITY_VERSION" &&
           "$payload_origin" == "$PAYLOAD_IDENTITY_ORIGIN" &&
           "$payload_origin_receipt" == "$PAYLOAD_IDENTITY_ORIGIN_RECEIPT" ]] ||
            fail "Snapshot provenance payload does not match the pinned install receipt."
    fi
    json_optional_string_into created_at "$provenance" createdAt
    created_epoch="$(parse_utc_epoch "$created_at")" ||
        fail "Snapshot provenance createdAt must be RFC3339 UTC."
    [[ -n "$created_epoch" ]] ||
        fail "Snapshot provenance createdAt must be RFC3339 UTC."

    canonical_path_into SNAPSHOT_NAMESPACE_RECEIPT "$namespace_path" || return
    canonical_path_into SNAPSHOT_INSTALL_RECEIPT "$install_path" || return
    SNAPSHOT_JSON="{
        \"action\":\"snapshot-validate\",
        \"status\":\"ready\",
        \"reason\":\"snapshot-provenance-valid\",
        \"provenance\":$(json_quote "$actual_provenance"),
        \"snapshotRoot\":$(json_quote "$SNAPSHOT_ROOT"),
        \"snapshotId\":$(json_quote "$snapshot_id"),
        \"marketplaceId\":$(json_quote "$marketplace_id"),
        \"pluginId\":$(json_quote "$plugin_id"),
        \"sourceFingerprint\":$(json_quote "$fingerprint"),
        \"namespaceReceipt\":$(json_quote "$SNAPSHOT_NAMESPACE_RECEIPT"),
        \"installReceipt\":$(json_quote "$SNAPSHOT_INSTALL_RECEIPT"),
        \"namespaceGeneration\":$namespace_generation,
        \"installGeneration\":$install_generation,
        \"payload\":{
            \"root\":$(json_quote "$payload_root"),
            \"version\":$(json_quote "$payload_version"),
            \"origin\":$(json_quote "$payload_origin"),
            \"originReceipt\":$payload_origin_receipt_json
        },
        \"operative\":false
    }"
    SNAPSHOT_MARKETPLACE_ID="$marketplace_id"
    SNAPSHOT_PLUGIN_ID="$plugin_id"
    SNAPSHOT_SOURCE_FINGERPRINT="$fingerprint"
    SNAPSHOT_NAMESPACE_GENERATION="$namespace_generation"
    SNAPSHOT_INSTALL_GENERATION="$install_generation"
}

stamp_snapshot_provenance() {
    local genesis_lock install_lock namespace_state snapshot_changed=false desired now
    [[ -n "$CONTEXT" ]] || fail "snapshot-stamp requires --context."
    [[ -n "$EXPECTED_MARKETPLACE_ID" ]] ||
        fail "snapshot-stamp requires --expected-marketplace-id."
    [[ -n "$EXPECTED_PLUGIN_ID" ]] ||
        fail "snapshot-stamp requires --expected-plugin-id."
    [[ -n "$SNAPSHOT_ID" ]] || fail "snapshot-stamp requires --snapshot-id."
    assert_snapshot_id "$SNAPSHOT_ID"
    normalize_expected_generation_into EXPECTED_NAMESPACE_GENERATION \
        "$EXPECTED_NAMESPACE_GENERATION" namespace.json
    normalize_expected_generation_into EXPECTED_INSTALL_GENERATION \
        "$EXPECTED_INSTALL_GENERATION" install.json
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis"
    install_lock="$CTX_CELL_ROOT/.locks/$EXPECTED_PLUGIN_ID.install.lock"
    acquire_lock "$genesis_lock" genesis "$EXPECTED_MARKETPLACE_ID"
    acquire_lock "$install_lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" "$CTX_CELL_ROOT"
    assert_expected_generation "$CTX_NAMESPACE_GENERATION" "$EXPECTED_NAMESPACE_GENERATION" "namespace.json"
    assert_expected_generation "$CTX_INSTALL_GENERATION" "$EXPECTED_INSTALL_GENERATION" "install.json"
    json_optional_string_into namespace_state "$CTX_NAMESPACE_RECEIPT" state
    [[ "$namespace_state" == active && "$CTX_INSTALL_STATE" == active ]] ||
        fail "Snapshot provenance requires active namespace and install receipts."
    resolve_snapshot_paths "$CTX_SNAPSHOTS_ROOT" "$SNAPSHOT_ID"
    if [[ -e "$SNAPSHOT_PROVENANCE" || -L "$SNAPSHOT_PROVENANCE" ]]; then
        validate_snapshot_provenance \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID"
    else
        load_payload_identity "$CTX_INSTALL_RECEIPT"
        now="$(utc_now)"
        desired="{
  \"schema\":\"copilot-extensions.snapshot-provenance\",
  \"version\":1,
  \"marketplaceId\":$(json_quote "$EXPECTED_MARKETPLACE_ID"),
  \"pluginId\":$(json_quote "$EXPECTED_PLUGIN_ID"),
  \"source\":{
    \"kind\":$(json_quote "$CTX_SOURCE_KIND"),
    \"canonical\":$(json_quote "$CTX_SOURCE_CANONICAL"),
    \"ref\":$(json_quote "$CTX_SOURCE_REF"),
    \"fingerprint\":$(json_quote "$CTX_SOURCE_FINGERPRINT")
  },
  \"snapshot\":{
    \"id\":$(json_quote "$SNAPSHOT_ID"),
    \"root\":$(json_quote "$SNAPSHOT_ROOT")
  },
  \"payload\":$PAYLOAD_IDENTITY_JSON,
  \"namespaceReceipt\":{
    \"path\":$(json_quote "$CTX_NAMESPACE_RECEIPT"),
    \"generation\":$CTX_NAMESPACE_GENERATION
  },
  \"installReceipt\":{
    \"path\":$(json_quote "$CTX_INSTALL_RECEIPT"),
    \"generation\":$CTX_INSTALL_GENERATION
  },
  \"createdAt\":$(json_quote "$now")
}"
        atomic_write_json "$SNAPSHOT_PROVENANCE" "$desired"
        snapshot_changed=true
        validate_snapshot_provenance \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID"
    fi
    release_lock
    release_lock
    SNAPSHOT_JSON="${SNAPSHOT_JSON/\"action\":\"snapshot-validate\"/\"action\":\"snapshot-stamp\"}"
    if [[ "$snapshot_changed" == true ]]; then
        SNAPSHOT_JSON="${SNAPSHOT_JSON/\"reason\":\"snapshot-provenance-valid\"/\"reason\":\"snapshot-provenance-published\"}"
    else
        SNAPSHOT_JSON="${SNAPSHOT_JSON/\"reason\":\"snapshot-provenance-valid\"/\"reason\":\"snapshot-provenance-current\"}"
    fi
    SNAPSHOT_JSON="${SNAPSHOT_JSON%\}},\"snapshotChanged\":$snapshot_changed,\"pluginRoot\":$(json_quote "$CTX_PLUGIN_ROOT")}"
    printf '%s\n' "$SNAPSHOT_JSON"
}

assert_json_object_length() {
    local file="$1" path="$2" expected="$3" label="$4"
    [[ "$(json_type_path "$file" "$path")" == object ]] ||
        fail "$label must be a JSON object."
    [[ "$(json_length_path "$file" "$path")" == "$expected" ]] ||
        fail "$label contains unknown or missing fields."
}

RUNTIME_VERSIONS_RELATIVE=""
RUNTIME_VERSIONS_ROOT=""
RUNTIME_SLOT_ROOT=""
RUNTIME_OWNERSHIP_PATH=""
RUNTIME_BUILD_PATH=""
RUNTIME_COMPLETION_PATH=""
SLOT_JSON=""
COMPLETION_JSON=""

resolve_runtime_slot_paths() {
    local runtime_version="$1" require_existing="${2:-false}"
    local install roots relative cursor part slot_root
    local parts=()

    assert_runtime_version "$runtime_version"
    install="$CTX_INSTALL_RECEIPT"
    roots="$(path_join roots versions)"
    json_optional_string_into relative "$install" "$roots"
    RUNTIME_VERSIONS_RELATIVE="$relative"
    cursor="$CTX_PLUGIN_ROOT"
    CANONICAL_PATH_PARTS=()
    canonical_split_path "$relative"
    parts=(${CANONICAL_PATH_PARTS[@]+"${CANONICAL_PATH_PARTS[@]}"})
    for part in ${parts[@]+"${parts[@]}"}; do
        [[ -n "$part" ]] || continue
        cursor="$cursor/$part"
        [[ ! -L "$cursor" ]] ||
            fail "Versions root may not traverse a symbolic link or reparse point."
        if [[ -e "$cursor" && ! -d "$cursor" ]]; then
            fail "Versions root path components must be ordinary directories."
        fi
    done
    if [[ "$require_existing" == true && ! -d "$cursor" ]]; then
        fail "Versions root must be an existing directory."
    fi
    canonical_path_into RUNTIME_VERSIONS_ROOT "$cursor" || return
    paths_equal "$RUNTIME_VERSIONS_ROOT" "$CTX_VERSIONS_ROOT" ||
        fail "Versions root does not match the validated install receipt."
    ! paths_equal "$RUNTIME_VERSIONS_ROOT" "$CTX_PLUGIN_ROOT" &&
        path_is_within "$RUNTIME_VERSIONS_ROOT" "$CTX_PLUGIN_ROOT" ||
        fail "Versions root must remain beneath the canonical plugin root."

    slot_root="$RUNTIME_VERSIONS_ROOT/$runtime_version"
    [[ ! -L "$slot_root" ]] ||
        fail "Runtime slot may not be a symbolic link or reparse point."
    if [[ -e "$slot_root" && ! -d "$slot_root" ]]; then
        fail "Runtime slot must be an ordinary directory."
    fi
    if [[ "$require_existing" == true && ! -d "$slot_root" ]]; then
        fail "Runtime slot must be an existing directory."
    fi
    canonical_path_into RUNTIME_SLOT_ROOT "$slot_root" || return
    parent_paths_equal "$RUNTIME_SLOT_ROOT" "$RUNTIME_VERSIONS_ROOT" ||
        fail "Runtime slot must be one direct child of versionsRoot."
    local slot_name
    basename_into slot_name "$RUNTIME_SLOT_ROOT" || return
    [[ "$slot_name" == "$runtime_version" ]] ||
        fail "Runtime slot does not retain the requested runtime version."
    RUNTIME_OWNERSHIP_PATH="$RUNTIME_SLOT_ROOT/.runtime-slot-ownership.json"
    [[ ! -L "$RUNTIME_OWNERSHIP_PATH" ]] ||
        fail "Runtime slot ownership may not be a symbolic link or reparse point."
}

resolve_runtime_slot_completion_paths() {
    RUNTIME_BUILD_PATH="$RUNTIME_SLOT_ROOT/.install-complete.json"
    RUNTIME_COMPLETION_PATH="$RUNTIME_SLOT_ROOT/.runtime-slot-completion.json"
    [[ ! -L "$RUNTIME_COMPLETION_PATH" ]] ||
        fail "Runtime slot completion may not be a symbolic link or reparse point."
}

ensure_versions_root_chain() {
    local cursor="$CTX_PLUGIN_ROOT" part
    local parts=()
    CANONICAL_PATH_PARTS=()
    canonical_split_path "$RUNTIME_VERSIONS_RELATIVE"
    parts=(${CANONICAL_PATH_PARTS[@]+"${CANONICAL_PATH_PARTS[@]}"})
    for part in ${parts[@]+"${parts[@]}"}; do
        [[ -n "$part" ]] || continue
        cursor="$cursor/$part"
        [[ ! -L "$cursor" ]] ||
            fail "Versions root may not traverse a symbolic link or reparse point."
        if [[ ! -e "$cursor" ]]; then
            if ! mkdir -- "$cursor" 2>/dev/null; then
                [[ ! -L "$cursor" && -d "$cursor" ]] ||
                    fail "Cannot create versions root component '$cursor'."
            fi
        fi
        [[ ! -L "$cursor" && -d "$cursor" ]] ||
            fail "Versions root path components must be ordinary directories."
    done
}

publish_json_no_replace() {
    local path="$1" content="$2" staging_parent="$3" temporary
    if ! temporary="$(mktemp "$staging_parent/.runtime-slot-marker.XXXXXX")"; then
        fail "Cannot stage runtime slot ownership beneath '$staging_parent'."
    fi
    TEMP_FILES+=("$temporary")
    printf '%s\n' "$content" >"$temporary"
    assert_all_locks_owned
    if ! ln -- "$temporary" "$path" 2>/dev/null; then
        if [[ -e "$path" || -L "$path" ]]; then
            fail "Runtime slot ownership appeared during publication; refusing replacement."
        fi
        fail "Cannot publish runtime slot ownership '$path' without replacement."
    fi
    rm -f -- "$temporary"
}

validate_runtime_slot_ownership() {
    local context="$1" durable_home="$2" expected_marketplace="$3" expected_plugin="$4"
    local snapshot_id="$5" runtime_version="$6"
    local expected_payload_root="${7:-}" expected_payload_version="${8:-}"
    local reservation_root="${9:-}" reservation_generation="${10:-}"
    local expected_schema=copilot-extensions.runtime-slot-ownership property_count=10
    local ownership actual ownership_document schema version
    local marketplace_id plugin_id source_fingerprint runtime_recorded_version
    local runtime_root snapshot_recorded_id snapshot_root snapshot_provenance
    local snapshot_recorded_sha256 snapshot_actual_sha256
    local namespace_path namespace_generation install_path install_generation created_at
    local namespace_state slot_empty=true entry
    local entries=()

    [[ -n "$context" ]] || fail "slot-validate requires --context."
    [[ -n "$expected_marketplace" ]] ||
        fail "slot-validate requires --expected-marketplace-id."
    [[ -n "$expected_plugin" ]] ||
        fail "slot-validate requires --expected-plugin-id."
    [[ -n "$snapshot_id" ]] || fail "slot-validate requires --snapshot-id."
    [[ -n "$runtime_version" ]] || fail "slot-validate requires --runtime-version."
    assert_marketplace_id "$expected_marketplace"
    assert_plugin_id "$expected_plugin"
    assert_snapshot_id "$snapshot_id"
    assert_runtime_version "$runtime_version"

    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" "" ""
    validate_snapshot_provenance \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" \
        "$snapshot_id" false "$expected_payload_root" "$expected_payload_version"
    resolve_runtime_slot_paths "$runtime_version" "$(if [[ -n "$reservation_root" ]]; then echo false; else echo true; fi)"
    ownership="$RUNTIME_OWNERSHIP_PATH"
    if [[ -n "$reservation_root" ]]; then
        ownership="$reservation_root/.runtime-slot-reservation.json"
        expected_schema=copilot-extensions.runtime-slot-reservation
        property_count=11
    elif [[ -e "$RUNTIME_SLOT_ROOT/.runtime-slot-reservation.json" ||
            -L "$RUNTIME_SLOT_ROOT/.runtime-slot-reservation.json" ]]; then
        fail "Runtime slot retains unfinished reservation evidence."
    fi
    [[ -e "$ownership" ]] || fail "Runtime slot ownership must exist."
    canonical_path_into actual "$ownership" true || return
    paths_equal "$actual" "$ownership" ||
        fail "Runtime slot ownership is not at its exact canonical location '$ownership'."
    [[ -f "$actual" && ! -L "$actual" ]] ||
        fail "Runtime slot ownership must be an ordinary file."
    capture_json_for_validation ownership_document "$actual" "Runtime slot ownership"

    assert_json_object_length "$ownership_document" "" "$property_count" "Runtime slot ownership"
    assert_json_object_length "$ownership_document" runtime 2 "Runtime slot ownership runtime identity"
    assert_json_object_length "$ownership_document" snapshot 4 "Runtime slot ownership snapshot identity"
    assert_json_object_length "$ownership_document" namespaceReceipt 2 "Runtime slot ownership namespace receipt"
    assert_json_object_length "$ownership_document" installReceipt 2 "Runtime slot ownership install receipt"

    json_optional_string_into schema "$ownership_document" schema
    version="$(json_optional_path "$ownership_document" version)"
    assert_json_type "$ownership_document" schema string "runtime slot ownership schema"
    assert_json_type "$ownership_document" version number "runtime slot ownership version"
    [[ "$schema" == "$expected_schema" && "$version" == 1 ]] ||
        fail "Runtime slot ownership has an unsupported schema or version."
    if [[ -n "$reservation_root" ]]; then
        local generation
        assert_json_type "$ownership_document" generation number "reservation generation"
        generation="$(json_optional_path "$ownership_document" generation)"
        matches "$generation" '^(0|[1-9][0-9]*)$' || fail "Invalid reservation generation."
        normalize_expected_generation_into generation "$generation" reservation
        [[ "$generation" == "$reservation_generation" ]] || fail "Reservation generation changed."
    fi
    json_optional_string_into marketplace_id "$ownership_document" marketplaceId
    json_optional_string_into plugin_id "$ownership_document" pluginId
    json_optional_string_into source_fingerprint "$ownership_document" sourceFingerprint
    json_optional_string_into runtime_recorded_version "$ownership_document" "$(path_join runtime version)"
    json_optional_string_into runtime_root "$ownership_document" "$(path_join runtime root)"
    json_optional_string_into snapshot_recorded_id "$ownership_document" "$(path_join snapshot id)"
    json_optional_string_into snapshot_root "$ownership_document" "$(path_join snapshot root)"
    json_optional_string_into snapshot_provenance "$ownership_document" "$(path_join snapshot provenance)"
    json_optional_string_into snapshot_recorded_sha256 "$ownership_document" \
        "$(path_join snapshot provenanceSha256)"
    json_optional_string_into namespace_path "$ownership_document" "$(path_join namespaceReceipt path)"
    namespace_generation="$(json_optional_path "$ownership_document" "$(path_join namespaceReceipt generation)")"
    json_optional_string_into install_path "$ownership_document" "$(path_join installReceipt path)"
    install_generation="$(json_optional_path "$ownership_document" "$(path_join installReceipt generation)")"
    json_optional_string_into created_at "$ownership_document" createdAt
    assert_json_type "$ownership_document" "$(path_join namespaceReceipt generation)" number \
        "runtime slot ownership namespace generation"
    assert_json_type "$ownership_document" "$(path_join installReceipt generation)" number \
        "runtime slot ownership install generation"
    assert_receipt_generation "$namespace_generation" \
        "runtime slot ownership namespace generation"
    assert_receipt_generation "$install_generation" \
        "runtime slot ownership install generation"
    parse_utc_epoch "$created_at" >/dev/null ||
        fail "runtime slot ownership createdAt must be RFC3339 UTC."

    is_absolute "$runtime_root" &&
        is_absolute "$snapshot_root" &&
        is_absolute "$snapshot_provenance" &&
        is_absolute "$namespace_path" &&
        is_absolute "$install_path" ||
        fail "Runtime slot ownership paths must be absolute."
    [[ "$marketplace_id" == "$SNAPSHOT_MARKETPLACE_ID" &&
       "$plugin_id" == "$SNAPSHOT_PLUGIN_ID" &&
       "$source_fingerprint" == "$SNAPSHOT_SOURCE_FINGERPRINT" &&
       "$runtime_recorded_version" == "$runtime_version" &&
       "$snapshot_recorded_id" == "$snapshot_id" &&
       "$namespace_generation" == "$SNAPSHOT_NAMESPACE_GENERATION" &&
       "$install_generation" == "$SNAPSHOT_INSTALL_GENERATION" ]] ||
        fail "Runtime slot ownership does not match the validated snapshot and installation receipts."
    snapshot_actual_sha256="$(digest_file "$SNAPSHOT_PROVENANCE")"
    [[ "$snapshot_recorded_sha256" == "$snapshot_actual_sha256" ]] ||
        fail "Runtime slot ownership does not match the validated snapshot and installation receipts."
    paths_equal "$runtime_root" "$RUNTIME_SLOT_ROOT" &&
        paths_equal "$snapshot_root" "$SNAPSHOT_ROOT" &&
        paths_equal "$snapshot_provenance" "$SNAPSHOT_PROVENANCE" &&
        paths_equal "$namespace_path" "$SNAPSHOT_NAMESPACE_RECEIPT" &&
        paths_equal "$install_path" "$SNAPSHOT_INSTALL_RECEIPT" ||
        fail "Runtime slot ownership does not match the validated snapshot and installation receipts."

    [[ -z "$reservation_root" ]] || return 0
    json_optional_string_into namespace_state "$CTX_NAMESPACE_RECEIPT" state
    shopt -s nullglob dotglob
    entries=("$RUNTIME_SLOT_ROOT"/*)
    shopt -u nullglob dotglob
    local entry_name
    for entry in ${entries[@]+"${entries[@]}"}; do
        basename_into entry_name "$entry" || return
        if [[ "$entry_name" != .runtime-slot-ownership.json ]]; then
            slot_empty=false
            break
        fi
    done
    SLOT_JSON="{
        \"action\":\"slot-validate\",
        \"status\":\"ready\",
        \"reason\":\"runtime-slot-ownership-valid\",
        \"slotRoot\":$(json_quote "$RUNTIME_SLOT_ROOT"),
        \"runtimeVersion\":$(json_quote "$runtime_version"),
        \"ownership\":$(json_quote "$actual"),
        \"snapshotId\":$(json_quote "$snapshot_id"),
        \"snapshotProvenance\":$(json_quote "$SNAPSHOT_PROVENANCE"),
        \"marketplaceId\":$(json_quote "$marketplace_id"),
        \"pluginId\":$(json_quote "$plugin_id"),
        \"sourceFingerprint\":$(json_quote "$source_fingerprint"),
        \"namespaceReceipt\":$(json_quote "$SNAPSHOT_NAMESPACE_RECEIPT"),
        \"installReceipt\":$(json_quote "$SNAPSHOT_INSTALL_RECEIPT"),
        \"namespaceGeneration\":$namespace_generation,
        \"installGeneration\":$install_generation,
        \"namespaceState\":$(json_quote "$namespace_state"),
        \"installState\":$(json_quote "$CTX_INSTALL_STATE"),
        \"slotEmpty\":$slot_empty,
        \"activated\":false,
        \"operative\":false
    }"
}

provision_runtime_slot() {
    local genesis_lock install_lock desired now provenance_sha slot_changed=false
    [[ -n "$CONTEXT" ]] || fail "slot-provision requires --context."
    [[ -n "$EXPECTED_MARKETPLACE_ID" ]] ||
        fail "slot-provision requires --expected-marketplace-id."
    [[ -n "$EXPECTED_PLUGIN_ID" ]] ||
        fail "slot-provision requires --expected-plugin-id."
    [[ -n "$SNAPSHOT_ID" ]] || fail "slot-provision requires --snapshot-id."
    [[ -n "$RUNTIME_VERSION" ]] || fail "slot-provision requires --runtime-version."
    assert_marketplace_id "$EXPECTED_MARKETPLACE_ID"
    assert_plugin_id "$EXPECTED_PLUGIN_ID"
    assert_snapshot_id "$SNAPSHOT_ID"
    assert_runtime_version "$RUNTIME_VERSION"

    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis"
    install_lock="$CTX_CELL_ROOT/.locks/$EXPECTED_PLUGIN_ID.install.lock"
    acquire_lock "$genesis_lock" genesis "$EXPECTED_MARKETPLACE_ID" "" \
        "$RUNTIME_SLOT_LOCK_TIMEOUT_SECONDS"
    acquire_lock "$install_lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$RUNTIME_SLOT_LOCK_TIMEOUT_SECONDS"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "" "$CTX_CELL_ROOT"
    resolve_runtime_slot_paths "$RUNTIME_VERSION" false
    if [[ -e "$RUNTIME_SLOT_ROOT" || -L "$RUNTIME_SLOT_ROOT" ]]; then
        validate_runtime_slot_ownership \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID" "$RUNTIME_VERSION" \
            "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
        release_lock
        release_lock
        SLOT_JSON="${SLOT_JSON/\"action\":\"slot-validate\"/\"action\":\"slot-provision\"}"
        SLOT_JSON="${SLOT_JSON/\"reason\":\"runtime-slot-ownership-valid\"/\"reason\":\"runtime-slot-ownership-current\"}"
        SLOT_JSON="${SLOT_JSON%\}},\"slotChanged\":false}"
        printf '%s\n' "$SLOT_JSON"
        return
    fi

    validate_snapshot_provenance \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID" true \
        "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
    ensure_versions_root_chain
    resolve_runtime_slot_paths "$RUNTIME_VERSION" false
    now="$(utc_now)"
    provenance_sha="$(digest_file "$SNAPSHOT_PROVENANCE")"
    desired="{
  \"schema\":\"copilot-extensions.runtime-slot-ownership\",
  \"version\":1,
  \"marketplaceId\":$(json_quote "$EXPECTED_MARKETPLACE_ID"),
  \"pluginId\":$(json_quote "$EXPECTED_PLUGIN_ID"),
  \"sourceFingerprint\":$(json_quote "$SNAPSHOT_SOURCE_FINGERPRINT"),
  \"runtime\":{
    \"version\":$(json_quote "$RUNTIME_VERSION"),
    \"root\":$(json_quote "$RUNTIME_SLOT_ROOT")
  },
  \"snapshot\":{
    \"id\":$(json_quote "$SNAPSHOT_ID"),
    \"root\":$(json_quote "$SNAPSHOT_ROOT"),
    \"provenance\":$(json_quote "$SNAPSHOT_PROVENANCE"),
    \"provenanceSha256\":$(json_quote "$provenance_sha")
  },
  \"namespaceReceipt\":{
    \"path\":$(json_quote "$SNAPSHOT_NAMESPACE_RECEIPT"),
    \"generation\":$SNAPSHOT_NAMESPACE_GENERATION
  },
  \"installReceipt\":{
    \"path\":$(json_quote "$SNAPSHOT_INSTALL_RECEIPT"),
    \"generation\":$SNAPSHOT_INSTALL_GENERATION
  },
  \"createdAt\":$(json_quote "$now")
}"
    local reservation generation
    generation="$(( (RANDOM << 30) | (RANDOM << 15) | RANDOM ))"
    reservation="${desired/copilot-extensions.runtime-slot-ownership/copilot-extensions.runtime-slot-reservation}"
    reservation="${reservation%\}},\"generation\":$generation}"
    if ! mkdir -- "$RUNTIME_SLOT_ROOT" 2>/dev/null; then
        if [[ -e "$RUNTIME_SLOT_ROOT" ]]; then
            fail "Runtime slot appeared during publication; refusing replacement."
        fi
        fail "Cannot create runtime slot '$RUNTIME_SLOT_ROOT'."
    fi
    TEMP_DIRS+=("$RUNTIME_SLOT_ROOT")
    # The first final-slot entry is evidence, never an unattributed temporary file.
    (set -o noclobber; printf '%s\n' "$reservation" >"$RUNTIME_SLOT_ROOT/.runtime-slot-reservation.json") ||
        fail "Cannot publish runtime slot reservation."
    publish_json_no_replace \
        "$RUNTIME_OWNERSHIP_PATH" "$desired" "$RUNTIME_SLOT_ROOT"
    assert_all_locks_owned
    rm -- "$RUNTIME_SLOT_ROOT/.runtime-slot-reservation.json"
    slot_changed=true
    validate_runtime_slot_ownership \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID" "$RUNTIME_VERSION" \
        "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
    release_lock
    release_lock
    SLOT_JSON="${SLOT_JSON/\"action\":\"slot-validate\"/\"action\":\"slot-provision\"}"
    SLOT_JSON="${SLOT_JSON/\"reason\":\"runtime-slot-ownership-valid\"/\"reason\":\"runtime-slot-ownership-published\"}"
    SLOT_JSON="${SLOT_JSON%\}},\"slotChanged\":$slot_changed}"
    printf '%s\n' "$SLOT_JSON"
}

BUILD_COMPLETED_AT=""
BUILD_PAYLOAD_SHA256=""
BUILD_RECEIPT_SHA256=""
BUILD_PID=""
SNAPSHOT_CONTENT_SHA256=""
COMPLETION_RECEIPT_JSON=""

validate_build_completion() {
    local runtime_version="$1"
    local version completed_at pid payload_hash capture pid_length smallest canonical_build

    [[ -e "$RUNTIME_BUILD_PATH" ]] ||
        fail "Build completion evidence must exist."
    [[ ! -L "$RUNTIME_BUILD_PATH" ]] ||
        fail "Build completion evidence may not be a symbolic link or reparse point."
    [[ -f "$RUNTIME_BUILD_PATH" ]] ||
        fail "Build completion evidence must be an ordinary file."
    canonical_path_into canonical_build "$RUNTIME_BUILD_PATH" true || return
    paths_equal "$canonical_build" "$RUNTIME_BUILD_PATH" ||
        fail "Build completion evidence is not at its exact canonical location '$RUNTIME_BUILD_PATH'."
    capture="$(mktemp "$RUNTIME_SLOT_ROOT/.install-complete.capture.XXXXXX")" ||
        fail "Cannot capture build completion evidence beneath '$RUNTIME_SLOT_ROOT'."
    TEMP_FILES+=("$capture")
    capture_regular_file \
        "$RUNTIME_BUILD_PATH" "Build completion evidence" "$capture" false true
    BUILD_RECEIPT_SHA256="$(digest_file "$capture")"
    assert_json_object_length "$capture" "" 4 "Build completion evidence"
    json_optional_string_into version "$capture" version
    json_optional_string_into completed_at "$capture" completed_at
    pid="$(json_optional_path "$capture" pid)"
    json_optional_string_into payload_hash "$capture" payload_hash
    assert_json_type "$capture" version string \
        "build completion evidence version"
    assert_json_type "$capture" completed_at string \
        "build completion evidence completed_at"
    assert_json_type "$capture" payload_hash string \
        "build completion evidence payload_hash"
    [[ "$version" == "$runtime_version" ]] ||
        fail "Build completion evidence version must match the runtime version."
    parse_utc_epoch "$completed_at" >/dev/null ||
        fail "build completion completed_at must be RFC3339 UTC."
    [[ "$(json_type_path "$capture" pid)" == number ]] &&
        matches "$pid" '^(0|[1-9][0-9]*)$' ||
        fail "Build completion evidence pid must be an integer from 0 through 9223372036854775807."
    pid_length="${#pid}"
    if ((pid_length > 19)); then
        fail "Build completion evidence pid must be an integer from 0 through 9223372036854775807."
    fi
    if ((pid_length == 19)); then
        smallest="$(
            printf '%s\n%s\n' "$pid" 9223372036854775807 |
                LC_ALL=C sort |
                head -n 1
        )"
        [[ "$smallest" == "$pid" ]] ||
            fail "Build completion evidence pid must be an integer from 0 through 9223372036854775807."
    fi
    [[ "$payload_hash" =~ ^[0-9a-f]{64}$ ]] ||
        fail "Build completion evidence payload_hash must be lowercase 64-hex."
    [[ "$payload_hash" == "$SNAPSHOT_CONTENT_SHA256" ]] ||
        fail "Build completion evidence payload_hash does not match the snapshot content digest."
    BUILD_COMPLETED_AT="$completed_at"
    BUILD_PAYLOAD_SHA256="$payload_hash"
    BUILD_PID="$pid"
    rm -f -- "$capture"
}

runtime_slot_completion_value() {
    local ownership_sha provenance_sha
    ownership_sha="$(digest_file "$RUNTIME_OWNERSHIP_PATH")"
    provenance_sha="$(digest_file "$SNAPSHOT_PROVENANCE")"
    COMPLETION_RECEIPT_JSON="{
  \"schema\":\"copilot.extensions/runtime-slot-completion/v1\",
  \"marketplaceId\":$(json_quote "$EXPECTED_MARKETPLACE_ID"),
  \"pluginId\":$(json_quote "$EXPECTED_PLUGIN_ID"),
  \"sourceFingerprint\":$(json_quote "$SNAPSHOT_SOURCE_FINGERPRINT"),
  \"runtime\":{
    \"version\":$(json_quote "$RUNTIME_VERSION"),
    \"root\":$(json_quote "$RUNTIME_SLOT_ROOT")
  },
  \"snapshot\":{
    \"id\":$(json_quote "$SNAPSHOT_ID"),
    \"provenance\":$(json_quote "$SNAPSHOT_PROVENANCE"),
    \"provenanceSha256\":$(json_quote "$provenance_sha"),
    \"contentSha256\":$(json_quote "$SNAPSHOT_CONTENT_SHA256")
  },
  \"ownership\":{
    \"path\":$(json_quote "$RUNTIME_OWNERSHIP_PATH"),
    \"sha256\":$(json_quote "$ownership_sha")
  },
  \"build\":{
    \"receipt\":$(json_quote "$RUNTIME_BUILD_PATH"),
    \"receiptSha256\":$(json_quote "$BUILD_RECEIPT_SHA256"),
    \"payloadSha256\":$(json_quote "$BUILD_PAYLOAD_SHA256"),
    \"pid\":$BUILD_PID
  },
  \"namespaceReceipt\":{
    \"path\":$(json_quote "$SNAPSHOT_NAMESPACE_RECEIPT"),
    \"generation\":$SNAPSHOT_NAMESPACE_GENERATION
  },
  \"installReceipt\":{
    \"path\":$(json_quote "$SNAPSHOT_INSTALL_RECEIPT"),
    \"generation\":$SNAPSHOT_INSTALL_GENERATION
  },
  \"completedAt\":$(json_quote "$BUILD_COMPLETED_AT")
}"
}

validate_runtime_slot_completion() {
    local context="$1" durable_home="$2" expected_marketplace="$3" expected_plugin="$4"
    local expected_payload_root="$5" expected_payload_version="$6"
    local snapshot_id="$7" runtime_version="$8"
    local actual actual_document schema marketplace_id plugin_id source_fingerprint
    local runtime_recorded_version runtime_root snapshot_recorded_id
    local snapshot_provenance snapshot_sha snapshot_content_sha ownership_path ownership_sha
    local build_receipt build_receipt_sha payload_sha build_pid namespace_path
    local namespace_generation install_path install_generation completed_at
    local actual_provenance_sha actual_ownership_sha pid_length smallest

    [[ -n "$context" ]] ||
        fail "slot-completion-validate requires --context."
    [[ -n "$expected_marketplace" ]] ||
        fail "slot-completion-validate requires --expected-marketplace-id."
    [[ -n "$expected_plugin" ]] ||
        fail "slot-completion-validate requires --expected-plugin-id."
    [[ -n "$expected_payload_root" ]] ||
        fail "slot-completion-validate requires --expected-payload-root."
    [[ -n "${expected_payload_version//[[:space:]]/}" ]] ||
        fail "slot-completion-validate requires --expected-payload-version."
    [[ -n "$snapshot_id" ]] ||
        fail "slot-completion-validate requires --snapshot-id."
    [[ -n "$runtime_version" ]] ||
        fail "slot-completion-validate requires --runtime-version."

    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" "" ""
    validate_snapshot_provenance \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" \
        "$snapshot_id" false "$expected_payload_root" "$expected_payload_version"
    validate_runtime_slot_ownership \
        "$context" "$durable_home" "$expected_marketplace" "$expected_plugin" \
        "$snapshot_id" "$runtime_version" \
        "$expected_payload_root" "$expected_payload_version"
    resolve_runtime_slot_paths "$runtime_version" true
    resolve_runtime_slot_completion_paths
    SNAPSHOT_CONTENT_SHA256="$(digest_snapshot_contents "$SNAPSHOT_ROOT")"

    [[ -e "$RUNTIME_COMPLETION_PATH" ]] ||
        fail "Runtime slot completion must exist."
    [[ -f "$RUNTIME_COMPLETION_PATH" && ! -L "$RUNTIME_COMPLETION_PATH" ]] ||
        fail "Runtime slot completion must be an ordinary file."
    canonical_path_into actual "$RUNTIME_COMPLETION_PATH" true || return
    paths_equal "$actual" "$RUNTIME_COMPLETION_PATH" ||
        fail "Runtime slot completion is not at its exact canonical location '$RUNTIME_COMPLETION_PATH'."
    capture_json_for_validation actual_document "$actual" "Runtime slot completion"

    assert_json_object_length "$actual_document" "" 11 "Runtime slot completion"
    assert_json_object_length "$actual_document" runtime 2 "Runtime slot completion runtime"
    assert_json_object_length "$actual_document" snapshot 4 "Runtime slot completion snapshot"
    assert_json_object_length "$actual_document" ownership 2 "Runtime slot completion ownership"
    assert_json_object_length "$actual_document" build 4 "Runtime slot completion build"
    assert_json_object_length "$actual_document" namespaceReceipt 2 \
        "Runtime slot completion namespaceReceipt"
    assert_json_object_length "$actual_document" installReceipt 2 \
        "Runtime slot completion installReceipt"

    json_optional_string_into schema "$actual_document" schema
    json_optional_string_into marketplace_id "$actual_document" marketplaceId
    json_optional_string_into plugin_id "$actual_document" pluginId
    json_optional_string_into source_fingerprint "$actual_document" sourceFingerprint
    json_optional_string_into runtime_recorded_version "$actual_document" "$(path_join runtime version)"
    json_optional_string_into runtime_root "$actual_document" "$(path_join runtime root)"
    json_optional_string_into snapshot_recorded_id "$actual_document" "$(path_join snapshot id)"
    json_optional_string_into snapshot_provenance "$actual_document" "$(path_join snapshot provenance)"
    json_optional_string_into snapshot_sha "$actual_document" "$(path_join snapshot provenanceSha256)"
    json_optional_string_into snapshot_content_sha "$actual_document" "$(path_join snapshot contentSha256)"
    json_optional_string_into ownership_path "$actual_document" "$(path_join ownership path)"
    json_optional_string_into ownership_sha "$actual_document" "$(path_join ownership sha256)"
    json_optional_string_into build_receipt "$actual_document" "$(path_join build receipt)"
    json_optional_string_into build_receipt_sha "$actual_document" "$(path_join build receiptSha256)"
    json_optional_string_into payload_sha "$actual_document" "$(path_join build payloadSha256)"
    build_pid="$(json_optional_path "$actual_document" "$(path_join build pid)")"
    json_optional_string_into namespace_path "$actual_document" "$(path_join namespaceReceipt path)"
    namespace_generation="$(json_optional_path "$actual_document" "$(path_join namespaceReceipt generation)")"
    json_optional_string_into install_path "$actual_document" "$(path_join installReceipt path)"
    install_generation="$(json_optional_path "$actual_document" "$(path_join installReceipt generation)")"
    json_optional_string_into completed_at "$actual_document" completedAt
    assert_json_type "$actual_document" "$(path_join namespaceReceipt generation)" number \
        "runtime slot completion namespaceReceipt generation"
    assert_json_type "$actual_document" "$(path_join installReceipt generation)" number \
        "runtime slot completion installReceipt generation"
    assert_receipt_generation "$namespace_generation" \
        "runtime slot completion namespaceReceipt generation"
    assert_receipt_generation "$install_generation" \
        "runtime slot completion installReceipt generation"
    parse_utc_epoch "$completed_at" >/dev/null ||
        fail "runtime slot completion completedAt must be RFC3339 UTC."
    [[ "$snapshot_sha" =~ ^[0-9a-f]{64}$ &&
       "$snapshot_content_sha" =~ ^[0-9a-f]{64}$ &&
       "$ownership_sha" =~ ^[0-9a-f]{64}$ &&
       "$build_receipt_sha" =~ ^[0-9a-f]{64}$ &&
       "$payload_sha" =~ ^[0-9a-f]{64}$ ]] ||
        fail "Runtime slot completion digests must be lowercase 64-hex."
    matches "$build_pid" '^(0|[1-9][0-9]*)$' ||
        fail "Runtime slot completion build.pid must be an integer from 0 through 9223372036854775807."
    pid_length="${#build_pid}"
    if ((pid_length > 19)); then
        fail "Runtime slot completion build.pid must be an integer from 0 through 9223372036854775807."
    fi
    if ((pid_length == 19)); then
        smallest="$(
            printf '%s\n%s\n' "$build_pid" 9223372036854775807 |
                LC_ALL=C sort |
                head -n 1
        )"
        [[ "$smallest" == "$build_pid" ]] ||
            fail "Runtime slot completion build.pid must be an integer from 0 through 9223372036854775807."
    fi

    is_absolute "$runtime_root" &&
        is_absolute "$snapshot_provenance" &&
        is_absolute "$ownership_path" &&
        is_absolute "$build_receipt" &&
        is_absolute "$namespace_path" &&
        is_absolute "$install_path" ||
        fail "Runtime slot completion paths must be absolute."
    actual_provenance_sha="$(digest_file "$SNAPSHOT_PROVENANCE")"
    actual_ownership_sha="$(digest_file "$RUNTIME_OWNERSHIP_PATH")"
    [[ "$schema" == copilot.extensions/runtime-slot-completion/v1 &&
       "$marketplace_id" == "$expected_marketplace" &&
       "$plugin_id" == "$expected_plugin" &&
       "$source_fingerprint" == "$SNAPSHOT_SOURCE_FINGERPRINT" &&
       "$runtime_recorded_version" == "$runtime_version" &&
       "$runtime_root" == "$RUNTIME_SLOT_ROOT" &&
       "$snapshot_recorded_id" == "$snapshot_id" &&
       "$snapshot_provenance" == "$SNAPSHOT_PROVENANCE" &&
       "$snapshot_sha" == "$actual_provenance_sha" &&
       "$snapshot_content_sha" == "$SNAPSHOT_CONTENT_SHA256" &&
       "$ownership_path" == "$RUNTIME_OWNERSHIP_PATH" &&
       "$ownership_sha" == "$actual_ownership_sha" &&
       "$build_receipt" == "$RUNTIME_BUILD_PATH" &&
       "$payload_sha" == "$SNAPSHOT_CONTENT_SHA256" &&
       "$namespace_path" == "$SNAPSHOT_NAMESPACE_RECEIPT" &&
       "$namespace_generation" == "$SNAPSHOT_NAMESPACE_GENERATION" &&
       "$install_path" == "$SNAPSHOT_INSTALL_RECEIPT" &&
       "$install_generation" == "$SNAPSHOT_INSTALL_GENERATION" ]] ||
        fail "Runtime slot completion does not match the validated snapshot, ownership, and installation receipts."

    BUILD_COMPLETED_AT="$completed_at"
    BUILD_PAYLOAD_SHA256="$payload_sha"
    BUILD_RECEIPT_SHA256="$build_receipt_sha"
    BUILD_PID="$build_pid"
    runtime_slot_completion_value
    COMPLETION_JSON="{
      \"action\":\"slot-completion-validate\",
      \"status\":\"ready\",
      \"reason\":\"runtime-slot-completion-valid\",
      \"slotRoot\":$(json_quote "$RUNTIME_SLOT_ROOT"),
      \"runtimeVersion\":$(json_quote "$runtime_version"),
      \"ownership\":$(json_quote "$RUNTIME_OWNERSHIP_PATH"),
      \"completion\":$(json_quote "$actual"),
      \"buildReceipt\":$(json_quote "$RUNTIME_BUILD_PATH"),
      \"receipt\":$COMPLETION_RECEIPT_JSON,
      \"snapshotId\":$(json_quote "$snapshot_id"),
      \"snapshotProvenance\":$(json_quote "$SNAPSHOT_PROVENANCE"),
      \"marketplaceId\":$(json_quote "$marketplace_id"),
      \"pluginId\":$(json_quote "$plugin_id"),
      \"sourceFingerprint\":$(json_quote "$source_fingerprint"),
      \"namespaceReceipt\":$(json_quote "$SNAPSHOT_NAMESPACE_RECEIPT"),
      \"installReceipt\":$(json_quote "$SNAPSHOT_INSTALL_RECEIPT"),
      \"namespaceGeneration\":$SNAPSHOT_NAMESPACE_GENERATION,
      \"installGeneration\":$SNAPSHOT_INSTALL_GENERATION,
      \"completedAt\":$(json_quote "$BUILD_COMPLETED_AT"),
      \"payloadSha256\":$(json_quote "$BUILD_PAYLOAD_SHA256"),
      \"activated\":false,
      \"operative\":false
    }"
}

publish_completion_json_no_replace() {
    local path="$1" content="$2" temporary
    if ! temporary="$(mktemp "$RUNTIME_SLOT_ROOT/.runtime-slot-completion.XXXXXX")"; then
        fail "Cannot stage runtime slot completion beneath '$RUNTIME_SLOT_ROOT'."
    fi
    TEMP_FILES+=("$temporary")
    printf '%s\n' "$content" >"$temporary"
    assert_all_locks_owned
    if ln -- "$temporary" "$path" 2>/dev/null; then
        rm -f -- "$temporary"
        return 0
    fi
    rm -f -- "$temporary"
    if [[ -e "$path" || -L "$path" ]]; then
        return 1
    fi
    fail "Cannot publish runtime slot completion '$path' without replacement."
}

complete_runtime_slot() {
    local genesis_lock install_lock created=false confirmed_snapshot_content_sha256
    [[ -n "$CONTEXT" ]] || fail "slot-complete requires --context."
    [[ -n "$EXPECTED_MARKETPLACE_ID" ]] ||
        fail "slot-complete requires --expected-marketplace-id."
    [[ -n "$EXPECTED_PLUGIN_ID" ]] ||
        fail "slot-complete requires --expected-plugin-id."
    [[ -n "$EXPECTED_PAYLOAD_ROOT" ]] ||
        fail "slot-complete requires --expected-payload-root."
    [[ -n "${EXPECTED_PAYLOAD_VERSION//[[:space:]]/}" ]] ||
        fail "slot-complete requires --expected-payload-version."
    [[ -n "$SNAPSHOT_ID" ]] || fail "slot-complete requires --snapshot-id."
    [[ -n "$RUNTIME_VERSION" ]] || fail "slot-complete requires --runtime-version."

    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis"
    install_lock="$CTX_CELL_ROOT/.locks/$EXPECTED_PLUGIN_ID.install.lock"
    acquire_lock "$genesis_lock" genesis "$EXPECTED_MARKETPLACE_ID" "" \
        "$RUNTIME_SLOT_COMPLETION_LOCK_TIMEOUT_SECONDS"
    acquire_lock "$install_lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$RUNTIME_SLOT_COMPLETION_LOCK_TIMEOUT_SECONDS"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "" "$CTX_CELL_ROOT"
    resolve_runtime_slot_paths "$RUNTIME_VERSION" true
    resolve_runtime_slot_completion_paths
    if [[ -e "$RUNTIME_COMPLETION_PATH" || -L "$RUNTIME_COMPLETION_PATH" ]]; then
        validate_runtime_slot_completion \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$EXPECTED_PAYLOAD_ROOT" \
            "$EXPECTED_PAYLOAD_VERSION" "$SNAPSHOT_ID" "$RUNTIME_VERSION"
    else
        validate_snapshot_provenance \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID" true \
            "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
        validate_runtime_slot_ownership \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$SNAPSHOT_ID" "$RUNTIME_VERSION" \
            "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
        SNAPSHOT_CONTENT_SHA256="$(digest_snapshot_contents "$SNAPSHOT_ROOT")"
        validate_build_completion "$RUNTIME_VERSION"
        runtime_slot_completion_value
        confirmed_snapshot_content_sha256="$(digest_snapshot_contents "$SNAPSHOT_ROOT")"
        [[ "$confirmed_snapshot_content_sha256" == "$SNAPSHOT_CONTENT_SHA256" ]] ||
            fail "Snapshot content changed before completion publication."
        if publish_completion_json_no_replace \
            "$RUNTIME_COMPLETION_PATH" "$COMPLETION_RECEIPT_JSON"; then
            created=true
        fi
        validate_runtime_slot_completion \
            "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$EXPECTED_PAYLOAD_ROOT" \
            "$EXPECTED_PAYLOAD_VERSION" "$SNAPSHOT_ID" "$RUNTIME_VERSION"
    fi
    release_lock
    release_lock
    COMPLETION_JSON="${COMPLETION_JSON/\"action\":\"slot-completion-validate\"/\"action\":\"slot-complete\"}"
    if [[ "$created" == true ]]; then
        COMPLETION_JSON="${COMPLETION_JSON/\"reason\":\"runtime-slot-completion-valid\"/\"reason\":\"runtime-slot-completion-published\"}"
    else
        COMPLETION_JSON="${COMPLETION_JSON/\"reason\":\"runtime-slot-completion-valid\"/\"reason\":\"runtime-slot-completion-current\"}"
    fi
    COMPLETION_JSON="${COMPLETION_JSON%\}},\"created\":$created}"
    printf '%s\n' "$COMPLETION_JSON"
}

lifecycle_path_evidence() {
    local path="$1"
    if [[ ! -e "$path" && ! -L "$path" ]]; then printf absent; return; fi
    [[ ! -L "$path" && ( -f "$path" || -d "$path" ) ]] ||
        fail "Lifecycle evidence may not be linked or non-regular."
    stat_file_metadata "$path" || fail "Cannot inspect lifecycle evidence."
    if [[ -f "$path" ]]; then digest_file "$path"; fi
}

resolve_reservation_target() {
    resolve_runtime_slot_paths "$RUNTIME_VERSION" false
    local digest parent name canonical_reservation
    digest="$(digest_record "$RUNTIME_SLOT_ROOT")"
    digest="${digest:0:16}"
    dirname_into parent "$RUNTIME_VERSIONS_ROOT" || return
    basename_into name "$RESERVATION_ROOT" || return
    is_absolute "$RESERVATION_ROOT" && [[ ! -L "$RESERVATION_ROOT" ]] ||
        fail "Reservation root must be absolute and may not be linked."
    if ! paths_equal "$RESERVATION_ROOT" "$RUNTIME_SLOT_ROOT"; then
        parent_paths_equal "$RESERVATION_ROOT" "$parent" &&
            matches "$name" "^\\.runtime-slot-$digest-([0-9a-f]{16}|[0-9a-f]{32})$" ||
            fail "Reservation root must be the exact slot or its attributable hidden sibling."
    fi
    canonical_path_into canonical_reservation "$RESERVATION_ROOT" || return
    [[ "$canonical_reservation" == "$RESERVATION_ROOT" ]] ||
        fail "Reservation root must retain its exact canonical spelling."
    RESERVATION_MARKER_ROOT="$parent"
}

release_runtime_slot() {
    [[ "$CONTEXT_SUPPLIED" == true && -n "$CONTEXT" && -n "$EXPECTED_MARKETPLACE_ID" &&
       -n "$EXPECTED_PLUGIN_ID" && -n "$RUNTIME_VERSION" && -n "$RESERVATION_ROOT" &&
       "$DURABLE_HOME_SUPPLIED" == true && -n "$EXPECTED_NAMESPACE_GENERATION" &&
       -n "$EXPECTED_INSTALL_GENERATION" && -n "$EXPECTED_RESERVATION_GENERATION" &&
       "$EXPECTED_RESERVATION_SHA256" =~ ^[0-9a-f]{64}$ ]] ||
        fail "slot-release requires explicit context, identities, reservation root/digest and all generations."
    normalize_expected_generation_into EXPECTED_NAMESPACE_GENERATION "$EXPECTED_NAMESPACE_GENERATION" namespace
    normalize_expected_generation_into EXPECTED_INSTALL_GENERATION "$EXPECTED_INSTALL_GENERATION" install
    normalize_expected_generation_into EXPECTED_RESERVATION_GENERATION "$EXPECTED_RESERVATION_GENERATION" reservation
    assert_marketplace_id "$EXPECTED_MARKETPLACE_ID"
    assert_plugin_id "$EXPECTED_PLUGIN_ID"
    assert_runtime_version "$RUNTIME_VERSION"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    acquire_lock "$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis" genesis "$EXPECTED_MARKETPLACE_ID" "" "$RUNTIME_SLOT_LOCK_TIMEOUT_SECONDS"
    acquire_lock "$CTX_CELL_ROOT/.locks/$EXPECTED_PLUGIN_ID.install.lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "$RUNTIME_SLOT_LOCK_TIMEOUT_SECONDS"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    resolve_reservation_target
    local status=ready reason=runtime-slot-reservation-absent released=false
    local current lkg receipt snapshot_id entry i directory_identity
    local evidence_paths=() evidence=() entries=()
    if [[ "$CTX_NAMESPACE_GENERATION" != "$EXPECTED_NAMESPACE_GENERATION" ||
          "$CTX_INSTALL_GENERATION" != "$EXPECTED_INSTALL_GENERATION" ]]; then
        status=revalidation-required; reason=generation-changed
    else
        local current_path="$RESERVATION_MARKER_ROOT/current-version" lkg_path="$RESERVATION_MARKER_ROOT/last-known-good"
        read_runtime_marker_into current "$current_path" "Current version marker"
        read_runtime_marker_into lkg "$lkg_path" "Last-known-good marker"
        [[ "$current" != "$RUNTIME_VERSION" && "$lkg" != "$RUNTIME_VERSION" ]] ||
            fail "A current or last-known-good reservation cannot be released."
        if [[ -e "$RESERVATION_ROOT" || -L "$RESERVATION_ROOT" ]]; then
            [[ -d "$RESERVATION_ROOT" && ! -L "$RESERVATION_ROOT" ]] || fail "Reservation must be an ordinary directory."
            receipt="$RESERVATION_ROOT/.runtime-slot-reservation.json"
            evidence_paths=("$CTX_NAMESPACE_RECEIPT" "$CTX_INSTALL_RECEIPT" "$current_path" "$lkg_path" "$RESERVATION_ROOT" "$receipt")
            for entry in ${evidence_paths[@]+"${evidence_paths[@]}"}; do evidence+=("$(lifecycle_path_evidence "$entry")"); done
            directory_identity="$(stat_file_metadata "$RESERVATION_ROOT" | cut -d '|' -f 2,3)"
            [[ -f "$receipt" && ! -L "$receipt" && "$(digest_file "$receipt")" == "$EXPECTED_RESERVATION_SHA256" ]] ||
                fail "Runtime slot reservation receipt changed."
            json_optional_string_into snapshot_id "$receipt" "$(path_join snapshot id)"
            validate_runtime_slot_ownership "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
                "$snapshot_id" "$RUNTIME_VERSION" "" "" "$RESERVATION_ROOT" "$EXPECTED_RESERVATION_GENERATION"
            COPILOT_PLUGIN_ROOT="" validate_context_receipt "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
            resolve_reservation_target
            shopt -s nullglob dotglob
            entries=("$RESERVATION_ROOT"/*)
            shopt -u nullglob dotglob
            [[ "${#entries[@]}" == 1 && "${entries[0]}" == "$receipt" ]] ||
                fail "Release requires exactly one matching reservation receipt and no other entries."
            assert_all_locks_owned
            for ((i=0; i<${#evidence_paths[@]}; i++)); do
                [[ "$(lifecycle_path_evidence "${evidence_paths[$i]}")" == "${evidence[$i]}" ]] ||
                    fail "Runtime slot release evidence changed or was replaced."
            done
            rm -- "$receipt"
            COPILOT_PLUGIN_ROOT="" validate_context_receipt "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
            resolve_reservation_target
            assert_all_locks_owned
            for ((i=0; i<${#evidence_paths[@]}-2; i++)); do
                [[ "$(lifecycle_path_evidence "${evidence_paths[$i]}")" == "${evidence[$i]}" ]] ||
                    fail "Runtime slot release evidence changed before directory removal."
            done
            [[ "$(stat_file_metadata "$RESERVATION_ROOT" | cut -d '|' -f 2,3)" == "$directory_identity" ]] ||
                fail "Runtime reservation directory was replaced."
            rmdir -- "$RESERVATION_ROOT" || fail "Runtime reservation directory is no longer empty."
            released=true; reason=runtime-slot-reservation-released
        fi
    fi
    printf '{"action":"slot-release","status":%s,"reason":%s,"released":%s,"slotRoot":%s,"runtimeVersion":%s,"reservationGeneration":%s,"namespaceGeneration":%s,"installGeneration":%s,"activated":false,"operative":false}\n' \
        "$(json_quote "$status")" "$(json_quote "$reason")" "$released" "$(json_quote "$RESERVATION_ROOT")" "$(json_quote "$RUNTIME_VERSION")" \
        "$EXPECTED_RESERVATION_GENERATION" "$CTX_NAMESPACE_GENERATION" "$CTX_INSTALL_GENERATION"
    release_lock
    release_lock
}

read_runtime_marker_into() {
    local variable="$1" path="$2" label="$3" actual raw value byte_count expected_size
    if [[ ! -e "$path" && ! -L "$path" ]]; then
        printf -v "$variable" ''
        return
    fi
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "$label may not be a symbolic link or reparse point."
    canonical_path_into actual "$path" true || return
    paths_equal "$actual" "$path" ||
        fail "$label is not at its exact canonical location '$path'."
    byte_count="$(wc -c <"$actual" | tr -d '[:space:]')"
    [[ "$byte_count" =~ ^[0-9]+$ && "$byte_count" -le 130 ]] ||
        fail "$label exceeds the portable 128-character runtime version limit."
    raw="$(cat -- "$actual"; printf '\034')" ||
        fail "Cannot read $(lowercase "$label") '$actual'."
    raw="${raw%$'\034'}"
    value="$raw"
    expected_size="${#value}"
    if [[ "$value" == *$'\r\n' ]]; then
        value="${value%$'\r\n'}"
        expected_size=$((${#value} + 2))
    elif [[ "$value" == *$'\n' ]]; then
        value="${value%$'\n'}"
        expected_size=$((${#value} + 1))
    fi
    [[ "$byte_count" == "$expected_size" &&
       -n "$value" &&
       "$value" != *$'\n'* &&
       "$value" != *$'\r'* &&
       "$value" == "${value#"${value%%[![:space:]]*}"}" &&
       "$value" == "${value%"${value##*[![:space:]]}"}" ]] ||
        fail "$label must contain exactly one runtime version."
    assert_runtime_version "$value"
    printf -v "$variable" '%s' "$value"
}

cutover_runtime_slot() {
    local genesis_lock install_lock actual_namespace_generation actual_install_generation
    local actual_current actual_lkg confirmed_current confirmed_lkg desired_lkg
    local published_current published_lkg current_matches namespace_state runtime_root
    local changed=false

    [[ -n "$CONTEXT" ]] || fail "slot-cutover requires --context."
    [[ -n "$EXPECTED_MARKETPLACE_ID" ]] ||
        fail "slot-cutover requires --expected-marketplace-id."
    [[ -n "$EXPECTED_PLUGIN_ID" ]] ||
        fail "slot-cutover requires --expected-plugin-id."
    [[ -n "$EXPECTED_PAYLOAD_ROOT" ]] ||
        fail "slot-cutover requires --expected-payload-root."
    [[ -n "${EXPECTED_PAYLOAD_VERSION//[[:space:]]/}" ]] ||
        fail "slot-cutover requires --expected-payload-version."
    [[ -n "$SNAPSHOT_ID" ]] || fail "slot-cutover requires --snapshot-id."
    [[ -n "$RUNTIME_VERSION" ]] || fail "slot-cutover requires --runtime-version."
    [[ -n "$EXPECTED_NAMESPACE_GENERATION" ]] ||
        fail "slot-cutover requires --expected-namespace-generation."
    [[ -n "$EXPECTED_INSTALL_GENERATION" ]] ||
        fail "slot-cutover requires --expected-install-generation."
    if [[ "$EXPECTED_CURRENT_VERSION_SUPPLIED" == "$EXPECT_CURRENT_ABSENT" ]]; then
        fail "Specify exactly one of --expected-current-version and --expect-current-absent."
    fi
    normalize_expected_generation_into EXPECTED_NAMESPACE_GENERATION \
        "$EXPECTED_NAMESPACE_GENERATION" namespace
    normalize_expected_generation_into EXPECTED_INSTALL_GENERATION \
        "$EXPECTED_INSTALL_GENERATION" install
    if [[ "$EXPECTED_CURRENT_VERSION_SUPPLIED" == true ]]; then
        assert_runtime_version "$EXPECTED_CURRENT_VERSION"
    fi

    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" ""
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis"
    install_lock="$CTX_CELL_ROOT/.locks/$EXPECTED_PLUGIN_ID.install.lock"
    acquire_lock "$genesis_lock" genesis "$EXPECTED_MARKETPLACE_ID" "" \
        "$RUNTIME_SLOT_COMPLETION_LOCK_TIMEOUT_SECONDS"
    acquire_lock "$install_lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$RUNTIME_SLOT_COMPLETION_LOCK_TIMEOUT_SECONDS"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "" "$CTX_CELL_ROOT"
    actual_namespace_generation="$CTX_NAMESPACE_GENERATION"
    actual_install_generation="$CTX_INSTALL_GENERATION"
    dirname_into runtime_root "$CTX_VERSIONS_ROOT" || return
    read_runtime_marker_into actual_current \
        "$runtime_root/current-version" "Current version marker"
    read_runtime_marker_into actual_lkg \
        "$runtime_root/last-known-good" "Last-known-good marker"

    if [[ "$actual_namespace_generation" != "$EXPECTED_NAMESPACE_GENERATION" ||
          "$actual_install_generation" != "$EXPECTED_INSTALL_GENERATION" ]]; then
        release_lock
        release_lock
        printf '{
  "action":"slot-cutover",
  "status":"revalidation-required",
  "reason":"generation-changed",
  "cutoverChanged":false,
  "runtimeVersion":%s,
  "currentVersion":%s,
  "lastKnownGoodVersion":%s,
  "namespaceGeneration":%s,
  "installGeneration":%s,
  "expectedNamespaceGeneration":%s,
  "expectedInstallGeneration":%s,
  "activated":false,
  "operative":false
}\n' \
            "$(json_quote "$RUNTIME_VERSION")" \
            "$(if [[ -n "$actual_current" ]]; then json_quote "$actual_current"; else printf null; fi)" \
            "$(if [[ -n "$actual_lkg" ]]; then json_quote "$actual_lkg"; else printf null; fi)" \
            "$actual_namespace_generation" "$actual_install_generation" \
            "$EXPECTED_NAMESPACE_GENERATION" "$EXPECTED_INSTALL_GENERATION"
        return
    fi
    json_optional_string_into namespace_state "$CTX_NAMESPACE_RECEIPT" state
    [[ "$namespace_state" == active && "$CTX_INSTALL_STATE" == active ]] ||
        fail "Runtime slot cutover requires active namespace and install receipts."
    if [[ "$EXPECT_CURRENT_ABSENT" == true ]]; then
        if [[ -n "$actual_current" ]]; then
            current_matches=false
        else
            current_matches=true
        fi
    elif [[ "$actual_current" == "$EXPECTED_CURRENT_VERSION" ]]; then
        current_matches=true
    else
        current_matches=false
    fi
    if [[ "$current_matches" != true ]]; then
        release_lock
        release_lock
        printf '{
  "action":"slot-cutover",
  "status":"revalidation-required",
  "reason":"current-version-changed",
  "cutoverChanged":false,
  "runtimeVersion":%s,
  "currentVersion":%s,
  "lastKnownGoodVersion":%s,
  "expectedCurrentVersion":%s,
  "expectedCurrentAbsent":%s,
  "namespaceGeneration":%s,
  "installGeneration":%s,
  "activated":false,
  "operative":false
}\n' \
            "$(json_quote "$RUNTIME_VERSION")" \
            "$(if [[ -n "$actual_current" ]]; then json_quote "$actual_current"; else printf null; fi)" \
            "$(if [[ -n "$actual_lkg" ]]; then json_quote "$actual_lkg"; else printf null; fi)" \
            "$(if [[ "$EXPECTED_CURRENT_VERSION_SUPPLIED" == true ]]; then json_quote "$EXPECTED_CURRENT_VERSION"; else printf null; fi)" \
            "$EXPECT_CURRENT_ABSENT" "$actual_namespace_generation" \
            "$actual_install_generation"
        return
    fi

    validate_runtime_slot_completion \
        "$CTX_INSTALL_RECEIPT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "$EXPECTED_PAYLOAD_ROOT" \
        "$EXPECTED_PAYLOAD_VERSION" "$SNAPSHOT_ID" "$RUNTIME_VERSION"
    read_runtime_marker_into confirmed_current \
        "$runtime_root/current-version" "Current version marker"
    read_runtime_marker_into confirmed_lkg \
        "$runtime_root/last-known-good" "Last-known-good marker"
    if [[ "$confirmed_current" != "$actual_current" ||
          "$confirmed_lkg" != "$actual_lkg" ]]; then
        release_lock
        release_lock
        printf '{
  "action":"slot-cutover",
  "status":"revalidation-required",
  "reason":"runtime-marker-changed",
  "cutoverChanged":false,
  "runtimeVersion":%s,
  "currentVersion":%s,
  "lastKnownGoodVersion":%s,
  "namespaceGeneration":%s,
  "installGeneration":%s,
  "activated":false,
  "operative":false
}\n' \
            "$(json_quote "$RUNTIME_VERSION")" \
            "$(if [[ -n "$confirmed_current" ]]; then json_quote "$confirmed_current"; else printf null; fi)" \
            "$(if [[ -n "$confirmed_lkg" ]]; then json_quote "$confirmed_lkg"; else printf null; fi)" \
            "$actual_namespace_generation" "$actual_install_generation"
        return
    fi

    desired_lkg="$RUNTIME_VERSION"
    if [[ "$actual_current" != "$RUNTIME_VERSION" || "$actual_lkg" != "$desired_lkg" ]]; then
        changed=true
    fi
    if [[ "$actual_current" != "$RUNTIME_VERSION" ]]; then
        atomic_write_text "$runtime_root/current-version" "$RUNTIME_VERSION"
    fi
    if [[ "$actual_lkg" != "$desired_lkg" ]]; then
        atomic_write_text "$runtime_root/last-known-good" "$desired_lkg"
    fi
    read_runtime_marker_into published_current \
        "$runtime_root/current-version" "Current version marker"
    read_runtime_marker_into published_lkg \
        "$runtime_root/last-known-good" "Last-known-good marker"
    [[ "$published_current" == "$RUNTIME_VERSION" &&
       "$published_lkg" == "$desired_lkg" ]] ||
        fail "Published runtime cutover markers did not validate as current: current='$published_current', last-known-good='$published_lkg', expected='$RUNTIME_VERSION'."
    release_lock
    release_lock
    printf '{
  "action":"slot-cutover",
  "status":"ready",
  "reason":%s,
  "cutoverChanged":%s,
  "runtimeVersion":%s,
  "previousVersion":%s,
  "currentVersion":%s,
  "lastKnownGoodVersion":%s,
  "currentMarker":%s,
  "lastKnownGoodMarker":%s,
  "completion":%s,
  "namespaceGeneration":%s,
  "installGeneration":%s,
  "activated":false,
  "operative":false
}\n' \
        "$(if [[ "$changed" == true ]]; then json_quote runtime-slot-cutover-published; else json_quote runtime-slot-cutover-current; fi)" \
        "$changed" "$(json_quote "$RUNTIME_VERSION")" \
        "$(if [[ -n "$actual_current" ]]; then json_quote "$actual_current"; else printf null; fi)" \
        "$(json_quote "$published_current")" "$(json_quote "$published_lkg")" \
        "$(json_quote "$runtime_root/current-version")" \
        "$(json_quote "$runtime_root/last-known-good")" \
        "$(json_quote "$RUNTIME_COMPLETION_PATH")" \
        "$actual_namespace_generation" "$actual_install_generation"
}

emit_source_identity() {
    printf '{'
    printf '"kind":%s,' "$(json_quote "$SOURCE_KIND")"
    printf '"canonical":%s,' "$(json_quote "$SOURCE_CANONICAL")"
    printf '"ref":%s,' "$(json_quote "$SOURCE_REF")"
    printf '"record":%s,' "$(json_quote "$SOURCE_RECORD")"
    printf '"sha256":%s,' "$(json_quote "$SOURCE_SHA256")"
    printf '"fingerprint":%s,' "$(json_quote "$SOURCE_FINGERPRINT")"
    printf '"marketplaceId":%s' "$(json_quote "$MARKETPLACE_ID")"
    printf '}\n'
}

emit_locator() {
    local delimiter="" value
    if [[ "$LOCATOR_KIND" == installed ]]; then
        printf '{"kind":"installed","copilotHome":%s,"marketplaceKey":%s,"declaredIn":[' \
            "$(json_quote "$LOCATOR_COPILOT_HOME")" "$(json_quote "$LOCATOR_MARKETPLACE_KEY")"
        for value in ${LOCATOR_DECLARED_IN[@]+"${LOCATOR_DECLARED_IN[@]}"}; do
            printf '%s%s' "$delimiter" "$(json_quote "$value")"
            delimiter=,
        done
        printf ']}'
    elif [[ "$LOCATOR_KIND" == directory ]]; then
        printf '{"kind":"directory","marketplaceRoot":%s}' "$(json_quote "$LOCATOR_MARKETPLACE_ROOT")"
    else
        printf 'null'
    fi
}

emit_resolved_context() {
    local payload="$1" durable_home="$2" cell_root plugin_root name
    local versions_root snapshots_root state_root run_root logs_root cache_root launchers_root repos_root namespace_receipt install_receipt
    canonical_path_into cell_root "$durable_home/marketplaces/$MARKETPLACE_ID" || return
    canonical_path_into plugin_root "$cell_root/plugins/$EVIDENCE_PLUGIN_ID" || return
    for name in versions snapshots state run logs cache launchers; do
        canonical_path_into "${name}_root" "$plugin_root/$name" || return
    done
    canonical_path_into repos_root "$cell_root/repos" || return
    canonical_path_into namespace_receipt "$cell_root/namespace.json" || return
    canonical_path_into install_receipt "$plugin_root/install.json" || return
    printf '{'
    printf '"action":"resolve",'
    printf '"source":{"kind":%s,"canonical":%s,"ref":%s,"record":%s},' \
        "$(json_quote "$SOURCE_KIND")" "$(json_quote "$SOURCE_CANONICAL")" \
        "$(json_quote "$SOURCE_REF")" "$(json_quote "$SOURCE_RECORD")"
    printf '"sourceFingerprint":%s,' "$(json_quote "$SOURCE_FINGERPRINT")"
    printf '"marketplaceId":%s,"marketplaceSlot":%s,' \
        "$(json_quote "$MARKETPLACE_ID")" "$(json_quote "$MARKETPLACE_ID")"
    printf '"pluginId":%s,"payloadRoot":%s,' \
        "$(json_quote "$EVIDENCE_PLUGIN_ID")" "$(json_quote "$payload")"
    printf '"cellRoot":%s,"pluginRoot":%s,' \
        "$(json_quote "$cell_root")" "$(json_quote "$plugin_root")"
    printf '"versionsRoot":%s,' "$(json_quote "$versions_root")"
    printf '"snapshotsRoot":%s,' "$(json_quote "$snapshots_root")"
    printf '"stateRoot":%s,' "$(json_quote "$state_root")"
    printf '"runRoot":%s,' "$(json_quote "$run_root")"
    printf '"logsRoot":%s,' "$(json_quote "$logs_root")"
    printf '"cacheRoot":%s,' "$(json_quote "$cache_root")"
    printf '"launchersRoot":%s,' "$(json_quote "$launchers_root")"
    printf '"reposRoot":%s,' "$(json_quote "$repos_root")"
    printf '"namespaceReceipt":%s,' "$(json_quote "$namespace_receipt")"
    printf '"installReceipt":%s,' "$(json_quote "$install_receipt")"
    printf '"locator":'
    emit_locator
    printf ',"existingCells":%s,"rebindRequired":false,"operative":false}\n' "$EXISTING_JSON"
}

capture_output() {
    local target="$1"
    shift
    local output status
    set +e
    output="$("$@" 2>&1)"
    status=$?
    set -e
    printf -v "$target" '%s' "$output"
    return "$status"
}

snapshot_value() {
    local snapshot="$1" key="$2" prefix line
    prefix="$key"$'\t'
    while IFS= read -r line; do
        if [[ "$line" == "$prefix"* ]]; then
            printf '%s' "${line#"$prefix"}"
            return 0
        fi
    done <<<"$snapshot"
    return 1
}

snapshot_hex() {
    LC_ALL=C od -An -v -tx1 | tr -d ' \n'
}

snapshot_hex_into() {
    local target="$1" snapshot="$2" key="$3" encoded escapes="" decoded=""
    encoded="$(snapshot_value "$snapshot" "${key}Hex")" || return 1
    matches "$encoded" '^([0-9a-f]{2})*$' ||
        fail "Invalid encoded snapshot value for '$key'."
    while [[ -n "$encoded" ]]; do
        escapes+="\\x${encoded:0:2}"
        encoded="${encoded:2}"
    done
    printf -v decoded '%b' "$escapes"
    printf -v "$target" '%s' "$decoded"
}

normalized_short_host() {
    local host
    host="$(hostname 2>/dev/null || uname -n 2>/dev/null || printf '')"
    host="${host%%.*}"
    lowercase "$host"
}

pid_is_live() {
    local pid="$1"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
    if kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    [[ -d "/proc/$pid" ]]
}

parse_utc_epoch() {
    local value="$1" epoch rendered
    [[ "$value" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] ||
        return 1
    if epoch="$(date -u -d "$value" +%s 2>/dev/null)"; then
        rendered="$(date -u -d "@$epoch" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null)" ||
            return 1
    elif epoch="$(date -j -u -f '%Y-%m-%dT%H:%M:%SZ' "$value" +%s 2>/dev/null)"; then
        rendered="$(date -j -u -r "$epoch" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null)" ||
            return 1
    else
        return 1
    fi
    [[ "$rendered" == "$value" ]] || return 1
    printf '%s' "$epoch"
}

json_bool_literal_or_null() {
    case "$1" in
        true | false) printf '%s' "$1" ;;
        *) printf 'null' ;;
    esac
}

json_number_literal_or_null() {
    if [[ -n "$1" ]]; then
        printf '%s' "$1"
    else
        printf 'null'
    fi
}

json_string_or_null() {
    if [[ -n "$1" ]]; then
        json_quote "$1"
    else
        printf 'null'
    fi
}

CURRENT_PLATFORM=""
CURRENT_PROFILE_HOME=""
CURRENT_WSL_DISTRO=""
CURRENT_WSL_DISTRO_TYPE=null
CURRENT_HOST=""

resolve_current_environment() {
    local uid passwd_entry="" home_path="" account=""
    [[ -n "$CURRENT_PROFILE_HOME" ]] && return 0
    CURRENT_PLATFORM=posix
    CURRENT_HOST="$(normalized_short_host)"
    uid="$(id -u 2>/dev/null)" || fail "Cannot determine the current account identity."
    if command -v getent >/dev/null 2>&1; then
        passwd_entry="$(getent passwd "$uid" 2>/dev/null || true)"
    fi
    if [[ -z "$passwd_entry" && -r /etc/passwd ]]; then
        passwd_entry="$(LC_ALL=C awk -F: -v uid="$uid" '$3 == uid { print; exit }' /etc/passwd)"
    fi
    if [[ -n "$passwd_entry" ]]; then
        home_path="$(printf '%s' "$passwd_entry" | LC_ALL=C cut -d: -f6)"
    elif command -v dscl >/dev/null 2>&1; then
        # A host may ship no `getent` and keep local accounts in a directory
        # service rather than /etc/passwd (which then lists only system
        # accounts), so both lookups above come back empty for a normal user.
        # Ask the directory for the home directly instead of failing.
        #
        # `id -un` is guarded so that a failure falls through to the error path
        # below rather than aborting the whole script under `set -e`, and the
        # record is parsed with a whitespace-tolerant prefix strip (the
        # separator after the key may be a tab or several spaces) that keeps the
        # remainder of the line verbatim, so a home path containing spaces
        # survives intact. `exit` takes only the first record.
        account="$(id -un 2>/dev/null || true)"
        if [[ -n "$account" ]]; then
            home_path="$(dscl . -read "/Users/$account" NFSHomeDirectory 2>/dev/null |
                LC_ALL=C awk '/^NFSHomeDirectory:/ {
                    sub(/^NFSHomeDirectory:[[:space:]]*/, "")
                    print
                    exit
                }' || true)"
        fi
    fi
    [[ -n "$home_path" ]] ||
        fail "Cannot determine the current account home from the account database."
    canonical_path_into CURRENT_PROFILE_HOME "$home_path" true || return
    guest_resolve_distribution "$CURRENT_PROFILE_HOME"
}

READ_ENV_PLATFORM=""
READ_ENV_HOME_REAL_PATH=""
READ_ENV_WSL_DISTRO=""
READ_ENV_WSL_DISTRO_TYPE=""

read_environment_tuple() {
    local file="$1" prefix="$2" label="$3" wsl_type
    [[ "$(json_type_path "$file" "$prefix")" == object ]] ||
        fail "$label must be a JSON object."
    json_optional_string_into READ_ENV_PLATFORM "$file" "$(path_join "$prefix" platform)"
    case "$READ_ENV_PLATFORM" in
        windows | posix) ;;
        *) fail "$label.platform must be windows or posix." ;;
    esac
    json_optional_string_into READ_ENV_HOME_REAL_PATH "$file" "$(path_join "$prefix" homeRealPath)"
    [[ -n "$READ_ENV_HOME_REAL_PATH" ]] ||
        fail "$label.homeRealPath must be a non-empty string."
    if [[ "$READ_ENV_PLATFORM" == windows ]]; then
        matches "$READ_ENV_HOME_REAL_PATH" '^[A-Za-z]:[\\/]|^\\\\[^\\/]+[\\/][^\\/]+([\\/]|$)' ||
            fail "$label.homeRealPath must be absolute."
    else
        is_absolute "$READ_ENV_HOME_REAL_PATH" ||
            fail "$label.homeRealPath must be absolute."
    fi
    wsl_type="$(json_optional_type_path "$file" "$(path_join "$prefix" wslDistro)")"
    READ_ENV_WSL_DISTRO_TYPE="$wsl_type"
    case "$wsl_type" in
        null) READ_ENV_WSL_DISTRO="" ;;
        string) json_optional_string_into READ_ENV_WSL_DISTRO "$file" "$(path_join "$prefix" wslDistro)" ;;
        *) fail "$label.wslDistro must be a string or null." ;;
    esac
    if [[ "$READ_ENV_PLATFORM" == windows && "$wsl_type" != null ]]; then
        fail "$label.wslDistro must be null on Windows."
    fi
}

LEGACY_PROBE_DECLARED=false
LEGACY_PROBE_RESULT=unknown
LEGACY_PROBE_CHECKED_AT=""

legacy_probe_snapshot() {
    local file="$1" prefix="${2-}" declared_path result_path checked_path checked_type checked_epoch
    declared_path="$(path_join "$prefix" declared)"
    result_path="$(path_join "$prefix" result)"
    checked_path="$(path_join "$prefix" checkedAt)"
    [[ "$(json_type_path "$file" "$prefix")" == object ]] ||
        fail "Legacy probe input must be a JSON object."
    [[ -n "$(json_optional_type_path "$file" "$declared_path")" ]] ||
        fail "Legacy probe input requires declared."
    [[ "$(json_type_path "$file" "$declared_path")" == boolean ]] ||
        fail "Legacy probe input declared must be a boolean."
    [[ -n "$(json_optional_type_path "$file" "$result_path")" ]] ||
        fail "Legacy probe input requires result."
    [[ "$(json_type_path "$file" "$result_path")" == string ]] ||
        fail "Legacy probe input result must be a string."
    [[ -n "$(json_optional_type_path "$file" "$checked_path")" ]] ||
        fail "Legacy probe input requires checkedAt."
    LEGACY_PROBE_DECLARED="$(json_optional_path "$file" "$declared_path")"
    json_optional_string_into LEGACY_PROBE_RESULT "$file" "$result_path"
    case "$LEGACY_PROBE_RESULT" in
        absent | present | unknown) ;;
        *) fail "Legacy probe input result must be absent, present, or unknown." ;;
    esac
    if [[ "$LEGACY_PROBE_DECLARED" != true && "$LEGACY_PROBE_RESULT" != unknown ]]; then
        fail "Legacy probe input result must be unknown when declared is false."
    fi
    checked_type="$(json_optional_type_path "$file" "$checked_path")"
    case "$checked_type" in
        null) LEGACY_PROBE_CHECKED_AT="" ;;
        string)
            json_optional_string_into LEGACY_PROBE_CHECKED_AT "$file" "$checked_path"
            checked_epoch="$(parse_utc_epoch "$LEGACY_PROBE_CHECKED_AT")" ||
                fail "Legacy probe input checkedAt must be RFC3339 UTC."
            [[ -n "$checked_epoch" ]] || fail "Legacy probe input checkedAt must be RFC3339 UTC."
            ;;
        *) fail "Legacy probe input checkedAt must be a string or null." ;;
    esac
}

policy_snapshot() {
    local file="$1" marketplace_id="$2" plugin_id="$3"
    local schema version installation_mode_type marketplaces_type path keys marketplace_key plugins_type
    local enabled_type plugin_path marketplace_path enabled reason scope plugin_key
    local global_enabled="" marketplace_enabled="" plugin_enabled=""
    [[ "$(json_type_path "$file" "")" == object ]] ||
        fail "Policy file must be a JSON object."
    [[ "$(json_type_path "$file" schema)" == string ]] ||
        fail "Policy schema must be a string."
    json_optional_string_into schema "$file" schema
    [[ "$schema" == copilot-extensions.installation-mode ]] ||
        fail "Policy schema must be copilot-extensions.installation-mode."
    [[ "$(json_type_path "$file" version)" == number ]] ||
        fail "Policy version must be a number."
    version="$(json_optional_path "$file" version)"
    [[ "$version" =~ ^[0-9]+$ ]] ||
        fail "Policy version must be a positive integer."
    if ((version > 1)); then
        printf 'state\tunsupported\nscope\tdefault\nenabled\tnull\nreason\tpolicy-version-unsupported\n'
        return 0
    fi
    ((version == 1)) || fail "Policy version must be 1."
    installation_mode_type="$(json_optional_type_path "$file" installationMode)"
    case "$installation_mode_type" in
        "") printf 'state\tvalid\nscope\tdefault\nenabled\tfalse\nreason\tpolicy-default-false\n'; return 0 ;;
        object) ;;
        *) fail "installationMode must be a JSON object." ;;
    esac

    enabled_type="$(json_optional_type_path "$file" "$(path_join installationMode enabled)")"
    case "$enabled_type" in
        "") ;;
        boolean) global_enabled="$(json_optional_path "$file" "$(path_join installationMode enabled)")" ;;
        *) fail "installationMode.enabled must be a boolean." ;;
    esac

    marketplaces_type="$(json_optional_type_path "$file" "$(path_join installationMode marketplaces)")"
    case "$marketplaces_type" in
        "") ;;
        object)
            keys="$(json_object_keys "$file" "$(path_join installationMode marketplaces)")"
            while IFS= read -r marketplace_key; do
                [[ -n "$marketplace_key" ]] || continue
                matches "$marketplace_key" '^[a-z0-9]+(-[a-z0-9]+)*--[0-9a-f]{16}$' ||
                    fail "Policy marketplace ids must be exact source-derived ids."
                marketplace_path="$(path_join "$(path_join installationMode marketplaces)" "$marketplace_key")"
                [[ "$(json_type_path "$file" "$marketplace_path")" == object ]] ||
                    fail "Policy marketplace entries must be JSON objects."
                enabled_type="$(json_optional_type_path "$file" "$(path_join "$marketplace_path" enabled)")"
                case "$enabled_type" in
                    "") ;;
                    boolean)
                        if [[ "$marketplace_key" == "$marketplace_id" ]]; then
                            marketplace_enabled="$(json_optional_path "$file" "$(path_join "$marketplace_path" enabled)")"
                        fi
                        ;;
                    *) fail "Policy marketplace enabled values must be booleans." ;;
                esac
                plugins_type="$(json_optional_type_path "$file" "$(path_join "$marketplace_path" plugins)")"
                case "$plugins_type" in
                    "") ;;
                    object)
                        path="$(path_join "$marketplace_path" plugins)"
                        while IFS= read -r plugin_key; do
                            [[ -n "$plugin_key" ]] || continue
                            assert_plugin_id "$plugin_key"
                            plugin_path="$(path_join "$path" "$plugin_key")"
                            [[ "$(json_type_path "$file" "$plugin_path")" == object ]] ||
                                fail "Policy plugin entries must be JSON objects."
                            enabled_type="$(json_optional_type_path "$file" "$(path_join "$plugin_path" enabled)")"
                            case "$enabled_type" in
                                "") ;;
                                boolean)
                                    if [[ "$marketplace_key" == "$marketplace_id" && "$plugin_key" == "$plugin_id" ]]; then
                                        plugin_enabled="$(json_optional_path "$file" "$(path_join "$plugin_path" enabled)")"
                                    fi
                                    ;;
                                *) fail "Policy plugin enabled values must be booleans." ;;
                            esac
                        done < <(json_object_keys "$file" "$path")
                        ;;
                    *) fail "Policy marketplace plugin maps must be JSON objects." ;;
                esac
            done <<<"$keys"
            ;;
        *) fail "installationMode.marketplaces must be a JSON object." ;;
    esac

    if [[ -n "$plugin_enabled" ]]; then
        scope=plugin
        enabled="$plugin_enabled"
    elif [[ -n "$marketplace_enabled" ]]; then
        scope=marketplace
        enabled="$marketplace_enabled"
    elif [[ -n "$global_enabled" ]]; then
        scope=global
        enabled="$global_enabled"
    else
        scope=default
        enabled=false
    fi
    if [[ "$enabled" == true ]]; then
        reason="policy-${scope}-true"
    else
        reason="policy-${scope}-false"
    fi
    printf 'state\tvalid\nscope\t%s\nenabled\t%s\nreason\t%s\n' "$scope" "$enabled" "$reason"
}

maintenance_sidecar_snapshot() {
    local file="$1" owner host pid reason entered_at expected_until entered_epoch expected_epoch now_epoch state
    local token="" admitted=false
    [[ "$(json_type_path "$file" "")" == object ]] ||
        fail "Maintenance sidecar must be a JSON object."
    [[ "$(json_type_path "$file" owner)" == string ]] || fail "Maintenance owner must be a string."
    [[ "$(json_type_path "$file" host)" == string ]] || fail "Maintenance host must be a string."
    [[ "$(json_type_path "$file" pid)" == number ]] || fail "Maintenance pid must be a number."
    [[ "$(json_type_path "$file" reason)" == string ]] || fail "Maintenance reason must be a string."
    [[ "$(json_type_path "$file" enteredAt)" == string ]] || fail "Maintenance enteredAt must be a string."
    [[ "$(json_type_path "$file" expectedUntil)" == string ]] || fail "Maintenance expectedUntil must be a string."
    json_optional_string_into owner "$file" owner
    json_optional_string_into host "$file" host
    pid="$(json_optional_path "$file" pid)"
    json_optional_string_into reason "$file" reason
    json_optional_string_into entered_at "$file" enteredAt
    json_optional_string_into expected_until "$file" expectedUntil
    [[ -n "$owner" && -n "$host" && -n "$reason" ]] ||
        fail "Maintenance sidecar fields must be non-empty."
    host="${host%%.*}"
    host="$(lowercase "$host")"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] ||
        fail "Maintenance pid must be a positive integer."
    entered_epoch="$(parse_utc_epoch "$entered_at")" ||
        fail "Maintenance enteredAt must be RFC3339 UTC."
    expected_epoch="$(parse_utc_epoch "$expected_until")" ||
        fail "Maintenance expectedUntil must be RFC3339 UTC."
    now_epoch="$(date -u +%s)"
    state=stale
    if [[ "$host" == "$CURRENT_HOST" ]] && pid_is_live "$pid" &&
        ((entered_epoch <= now_epoch)) && ((now_epoch <= expected_epoch)); then
        state=active
    fi
    # maintenance admission: token-env-v1. Only the active owner's exact
    # private token admits its own lifecycle commands; it is never printed.
    if [[ "$state" == active && -n "${COPILOT_EXTENSIONS_MAINTENANCE_TOKEN-}" ]]; then
        json_optional_string_into token "$file" token
        if ((${#token} >= 32)) && [[ "$token" == "$COPILOT_EXTENSIONS_MAINTENANCE_TOKEN" ]]; then
            admitted=true
        fi
    fi
    printf 'state\t%s\nowner\t%s\nhost\t%s\npid\t%s\nreason\t%s\nenteredAt\t%s\nexpectedUntil\t%s\nadmitted\t%s\n' \
        "$state" "$owner" "$host" "$pid" "$reason" "$entered_at" "$expected_until" "$admitted"
}

activation_snapshot() {
    local file="$1" durable_home="$2" marketplace_id="$3" plugin_id="$4" plugin_root="$5" legacy_root="$6"
    local schema version mode state context generation namespace_generation install_generation
    local cell_root current_install_generation
    [[ "$(json_type_path "$file" "")" == object ]] ||
        fail "Activation receipt must be a JSON object."
    [[ "$(json_type_path "$file" schema)" == string ]] ||
        fail "Activation schema must be a string."
    [[ "$(json_type_path "$file" version)" == number ]] ||
        fail "Activation version must be a number."
    json_optional_string_into schema "$file" schema
    version="$(json_optional_path "$file" version)"
    [[ "$schema" == copilot-extensions.installation-activation && "$version" == 1 ]] ||
        fail "Activation schema or version is unsupported."
    json_optional_string_into READ_ENV_PLATFORM "$file" marketplaceId
    [[ "$READ_ENV_PLATFORM" == "$marketplace_id" ]] ||
        fail "Activation marketplaceId does not match the resolved marketplace."
    json_optional_string_into READ_ENV_PLATFORM "$file" pluginId
    [[ "$READ_ENV_PLATFORM" == "$plugin_id" ]] ||
        fail "Activation pluginId does not match the resolved plugin."
    [[ "$(json_type_path "$file" mode)" == string ]] || fail "Activation mode must be a string."
    [[ "$(json_type_path "$file" state)" == string ]] || fail "Activation state must be a string."
    json_optional_string_into mode "$file" mode
    json_optional_string_into state "$file" state
    case "$mode/$state" in
        namespaced/active | legacy/deactivated) ;;
        *) fail "Activation mode/state is invalid." ;;
    esac
    read_environment_tuple "$file" environment "activation environment"
    if [[ "$READ_ENV_PLATFORM" != "$CURRENT_PLATFORM" ||
        "$READ_ENV_HOME_REAL_PATH" != "$CURRENT_PROFILE_HOME" ||
        "$READ_ENV_WSL_DISTRO_TYPE" != "$CURRENT_WSL_DISTRO_TYPE" ||
        "$READ_ENV_WSL_DISTRO" != "$CURRENT_WSL_DISTRO" ]]; then
        printf 'status\tforeign-environment\nmode\t%s\nstate\t%s\ncontextHex\t\nactivationGeneration\t\ninstallGeneration\t\nruntimeRootHex\t%s\n' \
            "$mode" "$state" \
            "$(printf '%s' "$([[ "$mode" == namespaced ]] && printf '%s' "$plugin_root" || printf '%s' "$legacy_root")" | snapshot_hex)"
        return 0
    fi
    [[ "$(json_type_path "$file" context)" == string ]] || fail "Activation context must be a string."
    json_optional_string_into context "$file" context
    is_absolute "$context" || fail "Activation context must be absolute."
    canonical_path_into cell_root "$durable_home/marketplaces/$marketplace_id" || return
    paths_equal "$context" "$plugin_root/install.json" ||
        fail "Activation context is not the canonical install receipt."
    [[ "$(json_type_path "$file" namespaceGeneration)" == number ]] ||
        fail "Activation namespaceGeneration must be a number."
    [[ "$(json_type_path "$file" installGeneration)" == number ]] ||
        fail "Activation installGeneration must be a number."
    [[ "$(json_type_path "$file" generation)" == number ]] ||
        fail "Activation generation must be a number."
    namespace_generation="$(json_optional_path "$file" namespaceGeneration)"
    install_generation="$(json_optional_path "$file" installGeneration)"
    generation="$(json_optional_path "$file" generation)"
    assert_receipt_generation "$namespace_generation" "activation namespaceGeneration"
    assert_receipt_generation "$install_generation" "activation installGeneration"
    assert_receipt_generation "$generation" "activation generation"
    [[ "$(json_type_path "$file" legacy)" == object ]] ||
        fail "Activation legacy evidence must be a JSON object."
    [[ "$(json_type_path "$file" "$(path_join legacy disposition)")" == string ]] ||
        fail "Activation legacy disposition must be a string."
    json_optional_string_into READ_ENV_PLATFORM "$file" "$(path_join legacy disposition)"
    case "$READ_ENV_PLATFORM" in
        absent | quiesced | retained-inert | restored) ;;
        *) fail "Activation legacy disposition is invalid." ;;
    esac
    legacy_probe_snapshot "$file" "$(path_join legacy probe)"
    [[ "$(json_type_path "$file" createdAt)" == string ]] ||
        fail "Activation createdAt must be a string."
    [[ "$(json_type_path "$file" updatedAt)" == string ]] ||
        fail "Activation updatedAt must be a string."
    json_optional_string_into READ_ENV_PLATFORM "$file" createdAt
    parse_utc_epoch "$READ_ENV_PLATFORM" >/dev/null ||
        fail "Activation createdAt must be RFC3339 UTC."
    json_optional_string_into READ_ENV_HOME_REAL_PATH "$file" updatedAt
    parse_utc_epoch "$READ_ENV_HOME_REAL_PATH" >/dev/null ||
        fail "Activation updatedAt must be RFC3339 UTC."
    [[ "$READ_ENV_HOME_REAL_PATH" < "$READ_ENV_PLATFORM" ]] &&
        fail "Activation updatedAt precedes createdAt."
    validate_context_receipt "$context" "$durable_home" "$marketplace_id" "$plugin_id" "" "$cell_root"
    current_install_generation="$(json_optional_path "$context" generation)"
    if [[ "$namespace_generation" != "$NS_GENERATION" || "$install_generation" != "$current_install_generation" ]]; then
        printf 'status\trevalidation-required\nmode\t%s\nstate\t%s\ncontextHex\t%s\nactivationGeneration\t%s\ninstallGeneration\t%s\nruntimeRootHex\t%s\n' \
            "$mode" "$state" "$(printf '%s' "$context" | snapshot_hex)" \
            "$generation" "$current_install_generation" \
            "$(printf '%s' "$([[ "$mode" == namespaced ]] && printf '%s' "$plugin_root" || printf '%s' "$legacy_root")" | snapshot_hex)"
        return 0
    fi
    printf 'status\tvalid\nmode\t%s\nstate\t%s\ncontextHex\t%s\nactivationGeneration\t%s\ninstallGeneration\t%s\nruntimeRootHex\t%s\n' \
        "$mode" "$state" "$(printf '%s' "$context" | snapshot_hex)" \
        "$generation" "$current_install_generation" \
        "$(printf '%s' "$([[ "$mode" == namespaced ]] && printf '%s' "$plugin_root" || printf '%s' "$legacy_root")" | snapshot_hex)"
}

activation_cas() {
    local context="$CONTEXT" cell_root plugin_root activation genesis_lock install_lock
    local actual_namespace_generation actual_install_generation actual_activation_generation=0
    local activation_info="" activation_status created_at now next_generation
    local checked_at_json wsl_distro_json activation_json

    [[ "$CONTEXT_SUPPLIED" == true && -n "$context" ]] ||
        fail "activation-cas requires --context."
    [[ -n "$EXPECTED_MARKETPLACE_ID" ]] ||
        fail "activation-cas requires --expected-marketplace-id."
    [[ -n "$EXPECTED_PLUGIN_ID" ]] ||
        fail "activation-cas requires --expected-plugin-id."
    assert_marketplace_id "$EXPECTED_MARKETPLACE_ID"
    assert_plugin_id "$EXPECTED_PLUGIN_ID"
    normalize_expected_generation_into EXPECTED_NAMESPACE_GENERATION \
        "$EXPECTED_NAMESPACE_GENERATION" namespace
    normalize_expected_generation_into EXPECTED_INSTALL_GENERATION \
        "$EXPECTED_INSTALL_GENERATION" install
    normalize_expected_generation_into EXPECTED_ACTIVATION_GENERATION \
        "$EXPECTED_ACTIVATION_GENERATION" activation
    case "$ACTIVATION_MODE/$ACTIVATION_STATE" in
        namespaced/active | legacy/deactivated) ;;
        *) fail "Activation mode/state pair is invalid." ;;
    esac
    case "$LEGACY_DISPOSITION" in
        absent | quiesced | retained-inert | restored) ;;
        *) fail "Activation legacy disposition is invalid." ;;
    esac
    [[ "$LEGACY_PROBE_JSON_SUPPLIED" == true || "$LEGACY_PROBE_FILE_SUPPLIED" == true ]] ||
        fail "activation-cas requires --legacy-probe-json or --legacy-probe-file."
    legacy_probe_snapshot "$LEGACY_PROBE_FILE"
    resolve_current_environment

    is_absolute "$context" || fail "Activation context must be absolute."
    canonical_path_into context "$context" true || return
    canonical_path_into cell_root "$DURABLE_HOME/marketplaces/$EXPECTED_MARKETPLACE_ID" || return
    canonical_path_into plugin_root "$cell_root/plugins/$EXPECTED_PLUGIN_ID" || return
    paths_equal "$context" "$plugin_root/install.json" ||
        fail "Activation context is not the canonical install receipt."
    if [[ -n "$LEGACY_ROOT" ]]; then
        is_absolute "$LEGACY_ROOT" || fail "--legacy-root must be absolute."
        canonical_path_into LEGACY_ROOT "$LEGACY_ROOT" || return
    else
        canonical_path_into LEGACY_ROOT "$CURRENT_PROFILE_HOME/.$EXPECTED_PLUGIN_ID" || return
    fi
    activation="$plugin_root/installation-activation.json"
    genesis_lock="$DURABLE_HOME/marketplaces/.locks/$EXPECTED_MARKETPLACE_ID.genesis"
    install_lock="$cell_root/.locks/$EXPECTED_PLUGIN_ID.install.lock"

    acquire_lock "$genesis_lock" genesis "$EXPECTED_MARKETPLACE_ID"
    acquire_lock "$install_lock" install "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID"
    COPILOT_PLUGIN_ROOT="" validate_context_receipt \
        "$context" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" "" "$cell_root"
    actual_namespace_generation="$NS_GENERATION"
    actual_install_generation="$(json_optional_path "$context" generation)"
    if [[ -e "$activation" || -L "$activation" ]]; then
        [[ -f "$activation" && ! -L "$activation" ]] ||
            fail "Existing activation receipt is invalid."
        activation_info="$(activation_snapshot \
            "$activation" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
            "$EXPECTED_PLUGIN_ID" "$plugin_root" "$LEGACY_ROOT")"
        activation_status="$(snapshot_value "$activation_info" status)"
        case "$activation_status" in
            valid | revalidation-required)
                actual_activation_generation="$(snapshot_value "$activation_info" activationGeneration)"
                ;;
            foreign-environment)
                fail "Existing activation receipt belongs to a foreign environment."
                ;;
            *)
                fail "Existing activation receipt is invalid."
                ;;
        esac
    fi

    if [[ "$actual_namespace_generation" != "$EXPECTED_NAMESPACE_GENERATION" ||
        "$actual_install_generation" != "$EXPECTED_INSTALL_GENERATION" ||
        "$actual_activation_generation" != "$EXPECTED_ACTIVATION_GENERATION" ]]; then
        release_lock
        release_lock
        printf '{'
        printf '"action":"activation-cas","status":"revalidation-required","reason":"generation-changed",'
        local activation_result=""
        if [[ -e "$activation" ]]; then
            canonical_path_into activation_result "$activation" || return
        fi
        printf '"activation":%s,' "$(json_string_or_null "$activation_result")"
        printf '"activationChanged":false,'
        printf '"activationGeneration":%s,' "$actual_activation_generation"
        printf '"namespaceGeneration":%s,' "$actual_namespace_generation"
        printf '"installGeneration":%s,' "$actual_install_generation"
        printf '"expectedActivationGeneration":%s,' "$EXPECTED_ACTIVATION_GENERATION"
        printf '"expectedNamespaceGeneration":%s,' "$EXPECTED_NAMESPACE_GENERATION"
        printf '"expectedInstallGeneration":%s,' "$EXPECTED_INSTALL_GENERATION"
        printf '"operative":false}\n'
        return 0
    fi

    local namespace_state install_state
    json_optional_string_into namespace_state "$cell_root/namespace.json" state
    json_optional_string_into install_state "$context" state
    [[ "$namespace_state" == active && "$install_state" == active ]] ||
        fail "Activation requires active namespace and install receipts."

    [[ "$actual_activation_generation" != 9223372036854775807 ]] ||
        fail "installation-activation.json generation cannot be incremented; explicit repair is required."
    next_generation=$((actual_activation_generation + 1))
    now="$(utc_now)"
    created_at="$now"
    if [[ -f "$activation" ]]; then
        json_optional_string_into created_at "$activation" createdAt "$now"
    fi
    if [[ -n "$LEGACY_PROBE_CHECKED_AT" ]]; then
        checked_at_json="$(json_quote "$LEGACY_PROBE_CHECKED_AT")"
    else
        checked_at_json=null
    fi
    if [[ "$CURRENT_WSL_DISTRO_TYPE" == string ]]; then
        wsl_distro_json="$(json_quote "$CURRENT_WSL_DISTRO")"
    else
        wsl_distro_json=null
    fi
    activation_json="{
  \"schema\":\"copilot-extensions.installation-activation\",
  \"version\":1,
  \"marketplaceId\":$(json_quote "$EXPECTED_MARKETPLACE_ID"),
  \"pluginId\":$(json_quote "$EXPECTED_PLUGIN_ID"),
  \"mode\":$(json_quote "$ACTIVATION_MODE"),
  \"state\":$(json_quote "$ACTIVATION_STATE"),
  \"environment\":{
    \"platform\":$(json_quote "$CURRENT_PLATFORM"),
    \"homeRealPath\":$(json_quote "$CURRENT_PROFILE_HOME"),
    \"wslDistro\":$wsl_distro_json
  },
  \"context\":$(json_quote "$context"),
  \"namespaceGeneration\":$actual_namespace_generation,
  \"installGeneration\":$actual_install_generation,
  \"generation\":$next_generation,
  \"legacy\":{
    \"disposition\":$(json_quote "$LEGACY_DISPOSITION"),
    \"probe\":{
      \"declared\":$LEGACY_PROBE_DECLARED,
      \"result\":$(json_quote "$LEGACY_PROBE_RESULT"),
      \"checkedAt\":$checked_at_json
    }
  },
  \"createdAt\":$(json_quote "$created_at"),
  \"updatedAt\":$(json_quote "$now")
}"
    atomic_write_json "$activation" "$activation_json"
    activation_info="$(activation_snapshot \
        "$activation" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" \
        "$EXPECTED_PLUGIN_ID" "$plugin_root" "$LEGACY_ROOT")"
    [[ "$(snapshot_value "$activation_info" status)" == valid ]] ||
        fail "Published activation receipt did not validate as current."
    release_lock
    release_lock
    canonical_path_into activation "$activation" || return
    printf '{'
    printf '"action":"activation-cas","status":"ready","reason":"activation-published",'
    printf '"activation":%s,"activationChanged":true,' "$(json_quote "$activation")"
    printf '"activationGeneration":%s,' "$next_generation"
    printf '"namespaceGeneration":%s,' "$actual_namespace_generation"
    printf '"installGeneration":%s,' "$actual_install_generation"
    printf '"environment":{"platform":%s,"homeRealPath":%s,"wslDistro":%s},' \
        "$(json_quote "$CURRENT_PLATFORM")" "$(json_quote "$CURRENT_PROFILE_HOME")" "$wsl_distro_json"
    printf '"mode":%s,"state":%s,"context":%s,"operative":false}\n' \
        "$(json_quote "$ACTIVATION_MODE")" "$(json_quote "$ACTIVATION_STATE")" "$(json_quote "$context")"
}

tombstone_snapshot() {
    local file="$1" durable_home="$2" current_marketplace_id="$3" current_plugin_id="$4"
    local schema version owner_marketplace_id owner_plugin_id activation_path activation_generation disposition activation_info activation_status activation_mode activation_state
    local owner_plugin_root legacy_parent
    [[ "$(json_type_path "$file" "")" == object ]] ||
        fail "Tombstone must be a JSON object."
    [[ "$(json_type_path "$file" schema)" == string ]] || fail "Tombstone schema must be a string."
    [[ "$(json_type_path "$file" version)" == number ]] || fail "Tombstone version must be a number."
    json_optional_string_into schema "$file" schema
    version="$(json_optional_path "$file" version)"
    [[ "$schema" == copilot-extensions.legacy-installation-ownership && "$version" == 1 ]] ||
        fail "Tombstone schema or version is unsupported."
    [[ "$(json_type_path "$file" marketplaceId)" == string ]] ||
        fail "Tombstone marketplaceId must be a string."
    [[ "$(json_type_path "$file" pluginId)" == string ]] ||
        fail "Tombstone pluginId must be a string."
    json_optional_string_into owner_marketplace_id "$file" marketplaceId
    json_optional_string_into owner_plugin_id "$file" pluginId
    matches "$owner_marketplace_id" '^[a-z0-9]+(-[a-z0-9]+)*--[0-9a-f]{16}$' ||
        fail "Tombstone marketplaceId must be an exact source-derived id."
    assert_plugin_id "$owner_plugin_id"
    if [[ -n "$current_plugin_id" && "$owner_plugin_id" != "$current_plugin_id" ]]; then
        fail "Tombstone pluginId does not match the resolved plugin."
    fi
    read_environment_tuple "$file" environment "tombstone environment"
    if [[ "$READ_ENV_PLATFORM" != "$CURRENT_PLATFORM" ||
        "$READ_ENV_HOME_REAL_PATH" != "$CURRENT_PROFILE_HOME" ||
        "$READ_ENV_WSL_DISTRO_TYPE" != "$CURRENT_WSL_DISTRO_TYPE" ||
        "$READ_ENV_WSL_DISTRO" != "$CURRENT_WSL_DISTRO" ]]; then
        printf 'status\tforeign-environment\ndisposition\torphaned-transfer\nownerMarketplaceId\t%s\nactivation\t\n' \
            "$owner_marketplace_id"
        return 0
    fi
    [[ "$(json_type_path "$file" activation)" == object ]] ||
        fail "Tombstone activation must be a JSON object."
    [[ "$(json_type_path "$file" "$(path_join activation path)")" == string ]] ||
        fail "Tombstone activation.path must be a string."
    [[ "$(json_type_path "$file" "$(path_join activation generation)")" == number ]] ||
        fail "Tombstone activation.generation must be a number."
    json_optional_string_into activation_path "$file" "$(path_join activation path)"
    activation_generation="$(json_optional_path "$file" "$(path_join activation generation)")"
    is_absolute "$activation_path" || fail "Tombstone activation.path must be absolute."
    assert_receipt_generation "$activation_generation" "tombstone activation generation"
    [[ "$(json_type_path "$file" transferredAt)" == string ]] ||
        fail "Tombstone transferredAt must be a string."
    json_optional_string_into READ_ENV_PLATFORM "$file" transferredAt
    parse_utc_epoch "$READ_ENV_PLATFORM" >/dev/null ||
        fail "Tombstone transferredAt must be RFC3339 UTC."
    paths_equal "$activation_path" "$durable_home/marketplaces/$owner_marketplace_id/plugins/$owner_plugin_id/installation-activation.json" ||
        fail "Tombstone activation.path is not canonical for its owner."
    if [[ ! -f "$activation_path" ]]; then
        printf 'status\torphaned-transfer\ndisposition\torphaned-transfer\nownerMarketplaceId\t%s\nactivation\t%s\n' \
            "$owner_marketplace_id" "$activation_path"
        return 0
    fi
    canonical_path_into owner_plugin_root "$durable_home/marketplaces/$owner_marketplace_id/plugins/$owner_plugin_id" || return
    dirname_into legacy_parent "$file" || return
    canonical_path_into legacy_parent "$legacy_parent" || return
    if ! capture_output activation_info activation_snapshot \
        "$activation_path" "$durable_home" "$owner_marketplace_id" "$owner_plugin_id" \
        "$owner_plugin_root" "$legacy_parent"; then
        printf 'status\torphaned-transfer\ndisposition\torphaned-transfer\nownerMarketplaceId\t%s\nactivation\t%s\n' \
            "$owner_marketplace_id" "$activation_path"
        return 0
    fi
    activation_status="$(snapshot_value "$activation_info" status || true)"
    activation_mode="$(snapshot_value "$activation_info" mode || true)"
    activation_state="$(snapshot_value "$activation_info" state || true)"
    if [[ "$activation_status" != valid || "$activation_mode" != namespaced || "$activation_state" != active ]]; then
        printf 'status\torphaned-transfer\ndisposition\torphaned-transfer\nownerMarketplaceId\t%s\nactivation\t%s\n' \
            "$owner_marketplace_id" "$activation_path"
        return 0
    fi
    if [[ "$(snapshot_value "$activation_info" activationGeneration || true)" != "$activation_generation" ]]; then
        printf 'status\torphaned-transfer\ndisposition\torphaned-transfer\nownerMarketplaceId\t%s\nactivation\t%s\n' \
            "$owner_marketplace_id" "$activation_path"
        return 0
    fi
    if [[ "$owner_marketplace_id" == "$current_marketplace_id" && "$owner_plugin_id" == "$current_plugin_id" ]]; then
        disposition=owned-by-current-cell
    else
        disposition=owned-by-other-cell
    fi
    printf 'status\tvalid\ndisposition\t%s\nownerMarketplaceId\t%s\nactivation\t%s\n' \
        "$disposition" "$owner_marketplace_id" "$activation_path"
}

payload_source_snapshot() {
    if [[ -n "$SOURCE_FILE" ]]; then
        [[ -n "$PLUGIN_ID" ]] || fail "Explicit source resolution requires --plugin-id."
        normalize_source "$SOURCE_FILE" ""
        EVIDENCE_PLUGIN_ID="$PLUGIN_ID"
        EVIDENCE_READABLE_NAME="${MARKETPLACE_KEY:-marketplace}"
    else
        resolve_installed_evidence "$PAYLOAD_ROOT" "$COPILOT_HOME" "$PROJECT_ROOT"
        if [[ "$EVIDENCE_FOUND" != true ]]; then
            resolve_directory_evidence "$PAYLOAD_ROOT" "$PLUGIN_ID" "$COPILOT_HOME" "$PROJECT_ROOT"
        fi
        if [[ "$EVIDENCE_FOUND" != true ]]; then
            fail "Cannot establish marketplace provenance for payload '$PAYLOAD_ROOT'. Supply an explicit source descriptor for management/development mode."
        fi
        [[ -z "$PLUGIN_ID" || "$PLUGIN_ID" == "$EVIDENCE_PLUGIN_ID" ]] ||
            fail "Expected plugin '$PLUGIN_ID', payload evidence identifies '$EVIDENCE_PLUGIN_ID'."
    fi
    assert_plugin_id "$EVIDENCE_PLUGIN_ID"
    derive_identity "$EVIDENCE_READABLE_NAME"
    printf 'marketplaceId\t%s\npluginId\t%s\nsourceFingerprint\t%s\n' \
        "$MARKETPLACE_ID" "$EVIDENCE_PLUGIN_ID" "$SOURCE_FINGERPRINT"
}

status_identity_snapshot() {
    payload_source_snapshot >/dev/null
    find_existing_source "$DURABLE_HOME" "$SOURCE_FINGERPRINT" "$MARKETPLACE_ID"
    if [[ "$EXISTING_JSON" =~ \"sameId\":false || "$EXISTING_JSON" =~ \"locatorMatch\":false ]]; then
        fail "Source '$SOURCE_FINGERPRINT' already owns another cell/locator; explicit rebind or new-cell intent is required."
    fi
    printf 'marketplaceId\t%s\npluginId\t%s\n' "$MARKETPLACE_ID" "$EVIDENCE_PLUGIN_ID"
}

POLICY_RESOLVED_PATH=""
POLICY_AUTHORITATIVE=false
POLICY_STATE=missing
POLICY_SCOPE=default
POLICY_ENABLED=false
POLICY_REASON=policy-default-false

resolve_policy_result() {
    local marketplace_id="$1" plugin_id="$2" snapshot policy_entry
    resolve_current_environment
    policy_entry="$CURRENT_PROFILE_HOME/.copilot-extensions/installation-mode.json"
    POLICY_AUTHORITATIVE=true
    if [[ -n "$POLICY_PATH" ]]; then
        policy_entry="$POLICY_PATH"
        POLICY_AUTHORITATIVE=false
    fi
    canonical_path_into POLICY_RESOLVED_PATH "$policy_entry" || return
    POLICY_STATE=missing
    POLICY_SCOPE=default
    POLICY_ENABLED=false
    POLICY_REASON=policy-default-false
    if [[ ! -e "$policy_entry" && ! -L "$policy_entry" ]]; then
        if [[ "$POLICY_AUTHORITATIVE" != true ]]; then
            POLICY_REASON=policy-injected-non-authoritative
        fi
        return 0
    fi
    if [[ -L "$policy_entry" || ! -f "$policy_entry" ]]; then
        POLICY_STATE=invalid
        POLICY_ENABLED=
        POLICY_REASON=policy-invalid
        return 0
    fi
    if ! capture_output snapshot policy_snapshot "$POLICY_RESOLVED_PATH" "$marketplace_id" "$plugin_id"; then
        POLICY_STATE=invalid
        POLICY_SCOPE=default
        POLICY_ENABLED=
        POLICY_REASON=policy-invalid
        return 0
    fi
    POLICY_STATE="$(snapshot_value "$snapshot" state || printf valid)"
    POLICY_SCOPE="$(snapshot_value "$snapshot" scope || printf default)"
    POLICY_ENABLED="$(snapshot_value "$snapshot" enabled || printf false)"
    POLICY_REASON="$(snapshot_value "$snapshot" reason || printf policy-default-false)"
    if [[ "$POLICY_AUTHORITATIVE" != true && "$POLICY_STATE" == valid ]]; then
        POLICY_REASON=policy-injected-non-authoritative
    fi
}

MAINTENANCE_STATE=inactive
MAINTENANCE_SCOPE=none
MAINTENANCE_MARKER=""
MAINTENANCE_SIDECAR=""
MAINTENANCE_OWNER=""
MAINTENANCE_HOST=""
MAINTENANCE_PID=""
MAINTENANCE_REASON_TEXT=""
MAINTENANCE_ENTERED_AT=""
MAINTENANCE_EXPECTED_UNTIL=""
MAINTENANCE_ADMITTED=false

apply_maintenance_marker() {
    local scope="$1" marker="$2" sidecar="$3" snapshot
    MAINTENANCE_SCOPE="$scope"
    MAINTENANCE_MARKER="$marker"
    MAINTENANCE_SIDECAR="$sidecar"
    MAINTENANCE_OWNER=""
    MAINTENANCE_HOST=""
    MAINTENANCE_PID=""
    MAINTENANCE_REASON_TEXT=""
    MAINTENANCE_ENTERED_AT=""
    MAINTENANCE_EXPECTED_UNTIL=""
    MAINTENANCE_ADMITTED=false
    if [[ -L "$marker" || -L "$sidecar" || ! -f "$sidecar" ]]; then
        MAINTENANCE_STATE=stale
        return 0
    fi
    if ! capture_output snapshot maintenance_sidecar_snapshot "$sidecar"; then
        MAINTENANCE_STATE=stale
        return 0
    fi
    MAINTENANCE_STATE="$(snapshot_value "$snapshot" state || printf stale)"
    MAINTENANCE_OWNER="$(snapshot_value "$snapshot" owner || true)"
    MAINTENANCE_HOST="$(snapshot_value "$snapshot" host || true)"
    MAINTENANCE_PID="$(snapshot_value "$snapshot" pid || true)"
    MAINTENANCE_REASON_TEXT="$(snapshot_value "$snapshot" reason || true)"
    MAINTENANCE_ENTERED_AT="$(snapshot_value "$snapshot" enteredAt || true)"
    MAINTENANCE_EXPECTED_UNTIL="$(snapshot_value "$snapshot" expectedUntil || true)"
    MAINTENANCE_ADMITTED="$(snapshot_value "$snapshot" admitted || printf false)"
}

resolve_maintenance_result() {
    local plugin_root="${1-}" user_marker user_sidecar plugin_marker plugin_sidecar
    resolve_current_environment
    MAINTENANCE_STATE=inactive
    MAINTENANCE_SCOPE=none
    MAINTENANCE_MARKER=""
    MAINTENANCE_SIDECAR=""
    MAINTENANCE_OWNER=""
    MAINTENANCE_HOST=""
    MAINTENANCE_PID=""
    MAINTENANCE_REASON_TEXT=""
    MAINTENANCE_ENTERED_AT=""
    MAINTENANCE_EXPECTED_UNTIL=""
    MAINTENANCE_ADMITTED=false
    user_marker="$CURRENT_PROFILE_HOME/.copilot-extensions/maintenance"
    user_sidecar="$CURRENT_PROFILE_HOME/.copilot-extensions/maintenance.json"
    if [[ -e "$user_marker" || -L "$user_marker" ]]; then
        apply_maintenance_marker user "$user_marker" "$user_sidecar"
        return 0
    fi
    if [[ -n "$plugin_root" ]]; then
        plugin_marker="$plugin_root/maintenance"
        plugin_sidecar="$plugin_root/maintenance.json"
        if [[ -e "$plugin_marker" || -L "$plugin_marker" ]]; then
            apply_maintenance_marker plugin "$plugin_marker" "$plugin_sidecar"
        fi
    fi
}

ACTIVATION_STATUS=missing
ACTIVATION_MODE=""
ACTIVATION_RUNTIME_STATE=""
ACTIVATION_PATH=""
ACTIVATION_CONTEXT=""
ACTIVATION_GENERATION=""
ACTIVATION_INSTALL_GENERATION=""
ACTIVATION_RUNTIME_ROOT=""

resolve_activation_result() {
    local durable_home="$1" marketplace_id="$2" plugin_id="$3" plugin_root="$4" legacy_root="$5" snapshot activation_entry
    ACTIVATION_STATUS=missing
    ACTIVATION_MODE=""
    ACTIVATION_RUNTIME_STATE=""
    ACTIVATION_PATH=""
    ACTIVATION_CONTEXT=""
    ACTIVATION_GENERATION=""
    ACTIVATION_INSTALL_GENERATION=""
    ACTIVATION_RUNTIME_ROOT=""
    [[ -n "$plugin_root" ]] || return 0
    activation_entry="$plugin_root/installation-activation.json"
    canonical_path_into ACTIVATION_PATH "$activation_entry" || return
    if [[ ! -e "$activation_entry" && ! -L "$activation_entry" ]]; then
        ACTIVATION_PATH=""
        return 0
    fi
    if [[ -L "$activation_entry" || ! -f "$activation_entry" ]]; then
        ACTIVATION_STATUS=invalid
        return 0
    fi
    if ! capture_output snapshot activation_snapshot "$ACTIVATION_PATH" "$durable_home" "$marketplace_id" "$plugin_id" "$plugin_root" "$legacy_root"; then
        ACTIVATION_STATUS=invalid
        return 0
    fi
    ACTIVATION_STATUS="$(snapshot_value "$snapshot" status || printf invalid)"
    ACTIVATION_MODE="$(snapshot_value "$snapshot" mode || true)"
    ACTIVATION_RUNTIME_STATE="$(snapshot_value "$snapshot" state || true)"
    snapshot_hex_into ACTIVATION_CONTEXT "$snapshot" context || true
    ACTIVATION_GENERATION="$(snapshot_value "$snapshot" activationGeneration || true)"
    ACTIVATION_INSTALL_GENERATION="$(snapshot_value "$snapshot" installGeneration || true)"
    snapshot_hex_into ACTIVATION_RUNTIME_ROOT "$snapshot" runtimeRoot || true
}

LEGACY_DISPOSITION=active
LEGACY_TOMBSTONE_PATH=""
LEGACY_OWNER_MARKETPLACE_ID=""
TOMBSTONE_STATUS=missing

resolve_tombstone_result() {
    local durable_home="$1" current_marketplace_id="$2" current_plugin_id="$3" legacy_root="$4" snapshot tombstone_entry
    LEGACY_DISPOSITION=active
    LEGACY_TOMBSTONE_PATH=""
    LEGACY_OWNER_MARKETPLACE_ID=""
    TOMBSTONE_STATUS=missing
    tombstone_entry="$legacy_root/.installation-ownership.json"
    canonical_path_into LEGACY_TOMBSTONE_PATH "$tombstone_entry" || return
    if [[ ! -e "$tombstone_entry" && ! -L "$tombstone_entry" ]]; then
        LEGACY_TOMBSTONE_PATH=""
        return 0
    fi
    if [[ -L "$tombstone_entry" || ! -f "$tombstone_entry" ]]; then
        TOMBSTONE_STATUS=orphaned-transfer
        LEGACY_DISPOSITION=orphaned-transfer
        return 0
    fi
    if ! capture_output snapshot tombstone_snapshot "$LEGACY_TOMBSTONE_PATH" "$durable_home" "$current_marketplace_id" "$current_plugin_id"; then
        TOMBSTONE_STATUS=orphaned-transfer
        LEGACY_DISPOSITION=orphaned-transfer
        return 0
    fi
    TOMBSTONE_STATUS="$(snapshot_value "$snapshot" status || printf orphaned-transfer)"
    LEGACY_DISPOSITION="$(snapshot_value "$snapshot" disposition || printf orphaned-transfer)"
    LEGACY_OWNER_MARKETPLACE_ID="$(snapshot_value "$snapshot" ownerMarketplaceId || true)"
    if [[ "$TOMBSTONE_STATUS" == foreign-environment ]]; then
        LEGACY_DISPOSITION=orphaned-transfer
    fi
}

PROVENANCE_BLOCKED=false
INVALID_CONTEXT=false
RESOLVED_MARKETPLACE_ID=""
RESOLVED_PLUGIN_ID=""
RESOLVED_PLUGIN_ROOT=""
RESOLVED_CELL_ROOT=""

resolve_status_identity() {
    local snapshot message context_name context_parent context_grandparent context_grandparent_name
    PROVENANCE_BLOCKED=false
    INVALID_CONTEXT=false
    RESOLVED_MARKETPLACE_ID=""
    RESOLVED_PLUGIN_ID=""
    RESOLVED_PLUGIN_ROOT=""
    RESOLVED_CELL_ROOT=""
    if [[ -n "$CONTEXT" ]]; then
        is_absolute "$CONTEXT" ||
            fail "The installation-context receipt pointer must be absolute."
        canonical_path_into CONTEXT "$CONTEXT" || return
        if capture_output snapshot validate_context_receipt \
            "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "${PLUGIN_ID:-$EXPECTED_PLUGIN_ID}" \
            "${EXPECTED_PAYLOAD_ROOT:-${PAYLOAD_ROOT:-}}" "$EXPECTED_CELL_ROOT"; then
            RESOLVED_MARKETPLACE_ID="$(json_optional_path "$CONTEXT" marketplaceId)"
            RESOLVED_PLUGIN_ID="$(json_optional_path "$CONTEXT" pluginId)"
        else
            INVALID_CONTEXT=true
            RESOLVED_PLUGIN_ID="${PLUGIN_ID:-$EXPECTED_PLUGIN_ID}"
            basename_into context_name "$CONTEXT" || return
            dirname_into context_parent "$CONTEXT" || return
            dirname_into context_grandparent "$context_parent" || return
            basename_into context_grandparent_name "$context_grandparent" || return
            if [[ "$context_name" == install.json &&
                "$context_grandparent_name" == plugins ]]; then
                basename_into RESOLVED_PLUGIN_ID "$context_parent" || return
                dirname_into RESOLVED_CELL_ROOT "$context_grandparent" || return
                basename_into RESOLVED_MARKETPLACE_ID "$RESOLVED_CELL_ROOT" || return
            fi
        fi
    else
        if ! capture_output snapshot status_identity_snapshot; then
            message="${snapshot#installation-context: }"
            if [[ -n "$SOURCE_FILE" ]]; then
                if [[ "$message" == *"already owns another cell/locator; explicit rebind or new-cell intent is required." ||
                    "$message" == *"is already occupied by a different full source fingerprint." ]]; then
                    PROVENANCE_BLOCKED=true
                    return 0
                fi
                fail "$message"
            fi
            case "$message" in
                "Expected plugin '"* ) fail "$message" ;;
                *)
                    PROVENANCE_BLOCKED=true
                    RESOLVED_PLUGIN_ID="${PLUGIN_ID:-$EXPECTED_PLUGIN_ID}"
                    if [[ -z "$RESOLVED_PLUGIN_ID" && -n "$PAYLOAD_ROOT" ]]; then
                        basename_into RESOLVED_PLUGIN_ID "$PAYLOAD_ROOT" || return
                    fi
                    return 0
                    ;;
            esac
        fi
        RESOLVED_MARKETPLACE_ID="$(snapshot_value "$snapshot" marketplaceId || true)"
        RESOLVED_PLUGIN_ID="$(snapshot_value "$snapshot" pluginId || true)"
    fi
    if [[ -n "$RESOLVED_MARKETPLACE_ID" && -n "$RESOLVED_PLUGIN_ID" ]]; then
        canonical_path_into RESOLVED_CELL_ROOT "$DURABLE_HOME/marketplaces/$RESOLVED_MARKETPLACE_ID" || return
        canonical_path_into RESOLVED_PLUGIN_ROOT "$RESOLVED_CELL_ROOT/plugins/$RESOLVED_PLUGIN_ID" || return
    fi
}

emit_environment_json() {
    printf '{"platform":%s,"homeRealPath":%s,"wslDistro":%s}' \
        "$(json_quote "$CURRENT_PLATFORM")" \
        "$(json_quote "$CURRENT_PROFILE_HOME")" \
        "$(json_string_or_null "$CURRENT_WSL_DISTRO")"
}

emit_maintenance_json() {
    printf '{'
    printf '"state":%s,' "$(json_quote "$MAINTENANCE_STATE")"
    printf '"scope":%s,' "$(json_quote "$MAINTENANCE_SCOPE")"
    printf '"marker":%s,' "$(json_string_or_null "$MAINTENANCE_MARKER")"
    printf '"sidecar":%s' "$(json_string_or_null "$MAINTENANCE_SIDECAR")"
    printf '}'
}

emit_policy_json() {
    printf '{'
    printf '"path":%s,' "$(json_quote "$POLICY_RESOLVED_PATH")"
    printf '"authoritative":%s,' "$([[ "$POLICY_AUTHORITATIVE" == true ]] && printf true || printf false)"
    printf '"state":%s,' "$(json_quote "$POLICY_STATE")"
    printf '"scope":%s,' "$(json_quote "$POLICY_SCOPE")"
    printf '"enabled":%s,' "$(json_bool_literal_or_null "$POLICY_ENABLED")"
    printf '"reason":%s' "$(json_quote "$POLICY_REASON")"
    printf '}'
}

emit_legacy_json() {
    printf '{'
    printf '"root":%s,' "$(json_quote "$LEGACY_ROOT")"
    printf '"probe":{"declared":%s,"result":%s,"checkedAt":%s},' \
        "$([[ "$LEGACY_PROBE_DECLARED" == true ]] && printf true || printf false)" \
        "$(json_quote "$LEGACY_PROBE_RESULT")" \
        "$(json_string_or_null "$LEGACY_PROBE_CHECKED_AT")"
    printf '"tombstone":%s,' "$(json_string_or_null "$LEGACY_TOMBSTONE_PATH")"
    printf '"disposition":%s,' "$(json_quote "$LEGACY_DISPOSITION")"
    printf '"ownerMarketplaceId":%s' "$(json_string_or_null "$LEGACY_OWNER_MARKETPLACE_ID")"
    printf '}'
}

DEPLOYMENT_JSON=""

runtime_download_origins() {
    local document="$1" prefix="$2" count index origin normalized authority host label previous separator=""
    local LC_ALL=C
    local -a origins=() labels=()
    [[ "$(json_type_path "$document" "$prefix")" == array ]] ||
        fail "runtimeProfiles.downloadOrigins must be a bounded JSON array."
    count="$(json_length_path "$document" "$prefix")"
    ((count <= 256)) || fail "runtimeProfiles.downloadOrigins must be a bounded JSON array."
    for ((index=0; index<count; index++)); do
        [[ "$(json_type_path "$document" "$(path_join "$prefix" "$index")")" == string ]] ||
            fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
        json_optional_into origin "$document" "$(path_join "$prefix" "$index")"
        ((${#origin} <= 2048)) && [[ "$origin" =~ ^[!-~]+$ ]] &&
            matches "$origin" '^[Hh][Tt][Tt][Pp][Ss]://([^/?#@%\\]+)(/)?$' ||
            fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
        normalized="$(normalize_git_url "$origin" 2>/dev/null)" ||
            fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
        normalized="${normalized%/}"
        [[ "$normalized" != *:0 ]] ||
            fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
        authority="${normalized#https://}"
        if [[ "$authority" == \[* ]]; then
            matches "$authority" '^(\[[0-9a-f:]+\])(:[0-9]+)?$' ||
                fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
        else
            host="${authority%%:*}"
            [[ "$host" != .* && "$host" != *. && "$host" != *..* ]] ||
                fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
            IFS=. read -r -a labels <<<"$host"
            for label in ${labels[@]+"${labels[@]}"}; do
                [[ "$label" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] ||
                    fail "runtimeProfiles.downloadOrigins requires exact HTTPS origins."
            done
        fi
        for previous in ${origins[@]+"${origins[@]}"}; do
            [[ "$previous" != "$normalized" ]] ||
                fail "runtimeProfiles.downloadOrigins contains duplicate origins."
        done
        origins+=("$normalized")
    done
    printf '['
    if ((${#origins[@]} > 0)); then
        while IFS= read -r origin; do
            printf '%s%s' "$separator" "$(json_quote "$origin")"
            separator=","
        done < <(printf '%s\n' "${origins[@]}" | LC_ALL=C sort)
    fi
    printf ']'
}

deployment_policy_snapshot() {
    local path="$1" actual_mode="$2" status="$3" runtime_root="$4"
    local encoded document="" schema version managed owner field value source_snapshot
    local source_marketplace source_plugin source_fingerprint ancestor ancestor_metadata
    if [[ ! -e "$path" && ! -L "$path" ]]; then
        # A failed existence test also covers EACCES and ENOTDIR. Only accept
        # absence after finding a searchable ordinary directory above it.
        dirname_into ancestor "$path" || return
        while [[ ! -e "$ancestor" && ! -L "$ancestor" ]]; do
            [[ "$ancestor" != / ]] ||
                fail "Cannot inspect runtime deployment policy ancestors."
            dirname_into ancestor "$ancestor" || return
        done
        ancestor_metadata="$(stat_file_metadata "$ancestor")" ||
            fail "Cannot inspect runtime deployment policy ancestor '$ancestor'."
        [[ ! -L "$ancestor" ]] && metadata_is_directory "$ancestor_metadata" ||
            fail "Runtime deployment policy ancestor '$ancestor' must be an ordinary directory."
        [[ -x "$ancestor" ]] ||
            fail "Runtime deployment policy ancestor '$ancestor' is not searchable."
        emit_deployment_json "$path" missing false true deployment-default-standalone
        return
    fi
    open_regular_file_once "$path" "Runtime deployment policy" true ||
        fail "Runtime deployment policy could not be opened safely without blocking."
    encoded="$(LC_ALL=C od -An -v -tx1 <&"$SAFE_FILE_FD" | tr -d ' \n')" ||
        fail "Cannot read runtime deployment policy."
    finish_regular_file_once "$path" "Runtime deployment policy" true
    # Bash strings cannot retain NUL. Reject it before decoding so corrupt JSON
    # cannot become an apparently valid policy through command substitution.
    ! matches "$encoded" '^([[:xdigit:]]{2})*00' ||
        fail "Runtime deployment policy contains a NUL byte."
    decode_hex_into document "$encoded"
    utf8_is_well_formed "$document" ||
        fail "Runtime deployment policy is not valid UTF-8."
    local DEPLOYMENT_DOCUMENT="$document"
    document=@DEPLOYMENT_DOCUMENT
    [[ "$(json_type_path "$document" "")" == object ]] ||
        fail "Runtime deployment policy must be a JSON object."
    json_optional_string_into schema "$document" schema
    [[ "$schema" == copilot-extensions.runtime-deployment ]] ||
        fail "Runtime deployment policy has an invalid schema."
    version="$(json_optional_path "$document" version)"
    [[ "$(json_type_path "$document" version)" == number &&
       "$version" =~ ^[1-9][0-9]*$ ]] ||
        fail "Runtime deployment policy version must be a positive integer."
    if [[ "$version" != 1 ]]; then
        emit_deployment_json "$path" unsupported null false \
            deployment-policy-version-unsupported null \
            "Runtime deployment policy version $version is unsupported." \
            "Repair the installation-owned runtime deployment policy explicitly."
        return
    fi
    local profiles="" profile_type field profile_value separator="" property_count profile_count recognized=0
    property_count="$(json_length_path "$document" "")"
    if [[ "$property_count" == 5 ]]; then
        profile_type="$(json_type_path "$document" runtimeProfiles)"
        [[ "$profile_type" == object ]] || fail "runtimeProfiles must be a JSON object."
        profile_count="$(json_length_path "$document" runtimeProfiles)"
        profiles="{"
        for field in allowSourceFallback backend downloadOrigins; do
            profile_type="$(json_type_path "$document" "$(path_join runtimeProfiles "$field")")"
            [[ -n "$profile_type" ]] || continue
            case "$field" in
                allowSourceFallback)
                    [[ "$profile_type" == boolean ]] ||
                        fail "runtimeProfiles.allowSourceFallback must be a JSON boolean."
                    profile_value="$(json_optional_path "$document" "$(path_join runtimeProfiles "$field")")"
                    ;;
                backend)
                    [[ "$profile_type" == string ]] ||
                        fail "runtimeProfiles.backend must be an explicit opaque capability reference."
                    json_optional_into profile_value "$document" "$(path_join runtimeProfiles "$field")"
                    [[ "$profile_value" =~ ^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$ ]] ||
                        fail "runtimeProfiles.backend must be an explicit opaque capability reference."
                    profile_value="$(json_quote "$profile_value")"
                    ;;
                downloadOrigins)
                    profile_value="$(runtime_download_origins "$document" "$(path_join runtimeProfiles "$field")")" ||
                        fail "runtimeProfiles.downloadOrigins is invalid."
                    ;;
                *) fail "runtimeProfiles supports only allowSourceFallback, backend and downloadOrigins." ;;
            esac
            profiles="$profiles$separator$(json_quote "$field"):$profile_value"
            separator=","
            recognized=$((recognized + 1))
        done
        [[ "$recognized" == "$profile_count" ]] ||
            fail "runtimeProfiles supports only allowSourceFallback, backend and downloadOrigins."
        profiles="$profiles}"
    elif [[ "$property_count" != 4 ]]; then
        fail "Runtime deployment policy has missing or unsupported fields."
    fi
    [[ "$(json_type_path "$document" managed)" == boolean ]] ||
        fail "Runtime deployment policy managed must be a JSON boolean."
    managed="$(json_optional_path "$document" managed)"
    [[ "$(json_type_path "$document" owner)" == object ]] ||
        fail "Runtime deployment policy belongs to another installation or environment."

    # Resolve invocation provenance again, independently of activation/context
    # receipts. Those receipts can select another source's runtime artifact.
    local PAYLOAD_ROOT="${PAYLOAD_ROOT:-${COPILOT_PLUGIN_ROOT:-}}"
    [[ -n "$PAYLOAD_ROOT" ]] ||
        fail "resolve requires --payload-root or COPILOT_PLUGIN_ROOT."
    is_absolute "$PAYLOAD_ROOT" || fail "The payload root must be absolute."
    canonical_path_into PAYLOAD_ROOT "$PAYLOAD_ROOT" true || return
    [[ -d "$PAYLOAD_ROOT" ]] ||
        fail "The payload root must be an existing directory: $PAYLOAD_ROOT"
    if [[ -n "${COPILOT_PLUGIN_ROOT:-}" ]]; then
        is_absolute "$COPILOT_PLUGIN_ROOT" || fail "COPILOT_PLUGIN_ROOT must be absolute."
        paths_equal "$PAYLOAD_ROOT" "$COPILOT_PLUGIN_ROOT" ||
            fail "COPILOT_PLUGIN_ROOT conflicts with --payload-root."
    fi
    source_snapshot="$(payload_source_snapshot)"
    source_marketplace="$(snapshot_value "$source_snapshot" marketplaceId)"
    source_plugin="$(snapshot_value "$source_snapshot" pluginId)"
    source_fingerprint="$(snapshot_value "$source_snapshot" sourceFingerprint)"
    [[ ( "$status" == ready ||
         ( "$status" == deactivation-required && "$actual_mode" == namespaced ) ) &&
       ( "$actual_mode" == legacy || "$actual_mode" == namespaced ) &&
       "$source_marketplace" == "$RESOLVED_MARKETPLACE_ID" &&
       "$source_plugin" == "$RESOLVED_PLUGIN_ID" ]] ||
        fail "Runtime deployment requires a resolved installation owner."
    assert_json_object_length "$document" owner 5 "Runtime deployment policy owner"
    for field in sourceFingerprint pluginId mode runtimeRoot; do
        case "$field" in
            sourceFingerprint) value="$source_fingerprint" ;;
            pluginId) value="$RESOLVED_PLUGIN_ID" ;;
            mode) value="$actual_mode" ;;
            runtimeRoot) value="$runtime_root" ;;
        esac
        [[ "$(json_type_path "$document" "$(path_join owner "$field")")" == string ]] ||
            fail "Runtime deployment policy belongs to another installation or environment."
        json_optional_into owner "$document" "$(path_join owner "$field")"
        [[ "$owner" == "$value" ]] ||
            fail "Runtime deployment policy belongs to another installation or environment."
    done
    assert_json_object_length "$document" "$(path_join owner environment)" 3 \
        "Runtime deployment policy owner environment"
    read_environment_tuple "$document" "$(path_join owner environment)" \
        "runtime deployment owner environment"
    [[ "$READ_ENV_PLATFORM" == "$CURRENT_PLATFORM" &&
       "$READ_ENV_HOME_REAL_PATH" == "$CURRENT_PROFILE_HOME" &&
       "$READ_ENV_WSL_DISTRO_TYPE" == "$CURRENT_WSL_DISTRO_TYPE" &&
       "$READ_ENV_WSL_DISTRO" == "$CURRENT_WSL_DISTRO" ]] ||
        fail "Runtime deployment policy belongs to another installation or environment."
    owner="{\"sourceFingerprint\":$(json_quote "$source_fingerprint"),\"pluginId\":$(json_quote "$RESOLVED_PLUGIN_ID"),\"mode\":$(json_quote "$actual_mode"),\"runtimeRoot\":$(json_quote "$runtime_root"),\"environment\":$(emit_environment_json)}"
    if [[ "$managed" == true ]]; then
        emit_deployment_json "$path" valid true false deployment-managed "$owner" "" \
            "Use explicit installation management to install or update this runtime; plugin bootstrap and first use may not publish it." "$profiles"
    elif [[ -n "$profiles" ]]; then
        emit_deployment_json "$path" valid false false runtime-profile-consumer-required "$owner" "" \
            "Runtime profile intent requires a profile-aware construction lifecycle; ordinary plugin publication cannot ignore it." "$profiles"
    else
        emit_deployment_json "$path" valid false true deployment-explicit-standalone "$owner" "" "" "$profiles"
    fi
}

emit_deployment_json() {
    local path="$1" state="$2" managed="$3" allow="$4" reason="$5"
    local owner="${6:-null}" diagnostic="${7:-}" recovery="${8:-}"
    printf '{"path":%s,"state":%s,"managed":%s,"allowPluginPublication":%s,"reason":%s,"owner":%s,"diagnostic":%s,"recovery":%s' \
        "$(json_quote "$path")" "$(json_quote "$state")" "$managed" "$allow" \
        "$(json_quote "$reason")" "$owner" "$(json_string_or_null "$diagnostic")" \
        "$(json_string_or_null "$recovery")"
    [[ -z "${9:-}" ]] || printf ',"runtimeProfiles":%s' "$9"
    printf '}'
}

resolve_deployment_result() {
    local actual_mode="$1" status="$2" runtime_root="$3" path deployment_snapshot
    path="${runtime_root:-$LEGACY_ROOT}"
    path="${path%/}/runtime-deployment.json"
    if capture_output deployment_snapshot deployment_policy_snapshot "$path" "$actual_mode" "$status" "$runtime_root"; then
        DEPLOYMENT_JSON="$deployment_snapshot"
    else
        DEPLOYMENT_JSON="$(emit_deployment_json "$path" invalid null false \
            deployment-policy-invalid null "${deployment_snapshot#installation-context: }" \
            "Repair the installation-owned runtime deployment policy explicitly.")"
    fi
}

emit_status_result() {
    local desired_mode="$1" actual_mode="$2" status="$3" runtime_root="$4" context_path="$5" activation_path="$6" activation_generation="$7" install_generation="$8" reason="$9" allow_mutation="${10-}" probe_reason="${11-}"
    printf '{'
    printf '"schema":"copilot-extensions.installation-resolution",'
    printf '"version":1,'
    printf '"marketplaceId":%s,' "$(json_string_or_null "$RESOLVED_MARKETPLACE_ID")"
    printf '"pluginId":%s,' "$(json_string_or_null "$RESOLVED_PLUGIN_ID")"
    printf '"environment":'
    emit_environment_json
    printf ','
    printf '"desiredMode":%s,' "$(json_string_or_null "$desired_mode")"
    printf '"actualMode":%s,' "$(json_string_or_null "$actual_mode")"
    printf '"status":%s,' "$(json_quote "$status")"
    printf '"maintenance":'
    emit_maintenance_json
    printf ','
    printf '"runtimeRoot":%s,' "$(json_string_or_null "$runtime_root")"
    printf '"context":%s,' "$(json_string_or_null "$context_path")"
    printf '"activation":%s,' "$(json_string_or_null "$activation_path")"
    printf '"activationGeneration":%s,' "$(json_number_literal_or_null "$activation_generation")"
    printf '"installGeneration":%s,' "$(json_number_literal_or_null "$install_generation")"
    printf '"reason":%s,' "$(json_quote "$reason")"
    printf '"policy":'
    emit_policy_json
    printf ','
    printf '"legacy":'
    emit_legacy_json
    if [[ "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication ]]; then
        printf ',"deployment":%s' "$DEPLOYMENT_JSON"
    fi
    if [[ -n "$allow_mutation" ]]; then
        printf ',"allowMutation":%s' "$([[ "$allow_mutation" == true ]] && printf true || printf false)"
        printf ',"probeReason":%s' "$(json_quote "$probe_reason")"
    fi
    printf '}'
}

run_status_action() {
    local desired_mode actual_mode runtime_root context_path activation_path activation_generation install_generation
    local status reason base_status base_reason active_namespaced
    local allow_mutation probe_reason exit_code
    resolve_current_environment
    legacy_probe_snapshot "${LEGACY_PROBE_FILE:-@LEGACY_PROBE_JSON}"
    resolve_status_identity
    resolve_policy_result "$RESOLVED_MARKETPLACE_ID" "$RESOLVED_PLUGIN_ID"
    resolve_maintenance_result "$RESOLVED_PLUGIN_ROOT"
    resolve_activation_result "$DURABLE_HOME" "$RESOLVED_MARKETPLACE_ID" "$RESOLVED_PLUGIN_ID" "$RESOLVED_PLUGIN_ROOT" "$LEGACY_ROOT"
    resolve_tombstone_result "$DURABLE_HOME" "$RESOLVED_MARKETPLACE_ID" "$RESOLVED_PLUGIN_ID" "$LEGACY_ROOT"

    desired_mode=""
    actual_mode=legacy
    runtime_root="$LEGACY_ROOT"
    context_path=""
    activation_path="$ACTIVATION_PATH"
    activation_generation="$ACTIVATION_GENERATION"
    install_generation="$ACTIVATION_INSTALL_GENERATION"
    active_namespaced=false
    if [[ "$ACTIVATION_STATUS" == valid || "$ACTIVATION_STATUS" == revalidation-required ]]; then
        actual_mode="$ACTIVATION_MODE"
        runtime_root="$ACTIVATION_RUNTIME_ROOT"
        context_path="$ACTIVATION_CONTEXT"
        if [[ "$ACTIVATION_MODE" == namespaced && "$ACTIVATION_RUNTIME_STATE" == active ]]; then
            active_namespaced=true
        fi
    elif [[ "$ACTIVATION_STATUS" == invalid ]]; then
        actual_mode=""
        runtime_root=""
        context_path=""
    elif [[ "$ACTIVATION_STATUS" == foreign-environment ]]; then
        actual_mode=""
        runtime_root=""
        context_path=""
    fi

    if [[ "$POLICY_STATE" == valid || "$POLICY_STATE" == missing ]]; then
        if [[ "$POLICY_AUTHORITATIVE" == true ]]; then
            if [[ "$POLICY_ENABLED" == true ]]; then
                desired_mode=namespaced
            else
                desired_mode=legacy
            fi
            base_reason="$POLICY_REASON"
        else
            if [[ "$active_namespaced" == true ]]; then
                desired_mode=namespaced
                base_reason=namespaced-active
            elif [[ "$POLICY_ENABLED" == true ]]; then
                desired_mode=legacy
                base_reason=policy-injected-non-authoritative
            else
                desired_mode=legacy
                base_reason="$POLICY_REASON"
            fi
        fi
    fi
    if [[ "$POLICY_AUTHORITATIVE" != true && "$active_namespaced" == true ]]; then
        desired_mode=namespaced
    fi

    if [[ "$active_namespaced" == true ]]; then
        if [[ "$desired_mode" == legacy && "$POLICY_AUTHORITATIVE" == true ]]; then
            base_status=deactivation-required
            base_reason=deactivation-required
        else
            base_status=ready
            base_reason=namespaced-active
        fi
    elif [[ "$desired_mode" == namespaced ]]; then
        if [[ "$ACTIVATION_STATUS" == missing &&
            "$LEGACY_PROBE_DECLARED" == true && "$LEGACY_PROBE_RESULT" == absent ]]; then
            base_status=ready
            base_reason=activation-required
        else
            base_status=migration-required
            base_reason=migration-required
        fi
    elif [[ -n "$desired_mode" ]]; then
        base_status=ready
        base_reason="$base_reason"
    else
        base_status=ready
        base_reason=policy-default-false
    fi

    status="$base_status"
    reason="$base_reason"
    if [[ "$POLICY_STATE" == invalid ]]; then
        status=invalid
        reason=policy-invalid
    elif [[ "$POLICY_STATE" == unsupported ]]; then
        status=invalid
        reason=policy-version-unsupported
    elif [[ "$INVALID_CONTEXT" == true ]]; then
        status=invalid
        reason=context-invalid
    elif [[ "$ACTIVATION_STATUS" == invalid ]]; then
        status=invalid
        reason=activation-invalid
    elif [[ "$MAINTENANCE_STATE" == active && "$MAINTENANCE_ADMITTED" != true ]]; then
        status=maintenance-blocked
        reason=maintenance-active
    elif [[ "$MAINTENANCE_STATE" == stale ]]; then
        status=maintenance-blocked
        reason=maintenance-stale
    elif [[ "$ACTIVATION_STATUS" == foreign-environment || "$TOMBSTONE_STATUS" == foreign-environment ]]; then
        status=foreign-environment
        reason=foreign-environment
    elif [[ "$TOMBSTONE_STATUS" == orphaned-transfer ]]; then
        status=orphaned-transfer
        reason=orphaned-transfer
    elif [[ "$ACTIVATION_STATUS" == revalidation-required ]]; then
        status=revalidation-required
        reason=revalidation-required
    elif [[ "$PROVENANCE_BLOCKED" == true ]]; then
        status=provenance-blocked
        reason=provenance-blocked
    fi
    if [[ "$PROVENANCE_BLOCKED" == true || "$INVALID_CONTEXT" == true ]]; then
        desired_mode=""
        actual_mode=""
        runtime_root=""
        context_path=""
        activation_path=""
        activation_generation=""
        install_generation=""
    fi

    if [[ "$ACTION" == status || "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication ]]; then
        if [[ "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication ]]; then
            resolve_deployment_result "$actual_mode" "$status" "$runtime_root"
        fi
        emit_status_result "$desired_mode" "$actual_mode" "$status" "$runtime_root" \
            "$context_path" "$activation_path" "$activation_generation" "$install_generation" "$reason"
        printf '\n'
        # This exit status reports only the deployment-policy conjunct.
        if [[ "$ACTION" == probe-plugin-publication &&
              "$(json_optional_path @DEPLOYMENT_JSON allowPluginPublication)" != true ]]; then
            return 3
        fi
        return 0
    fi

    allow_mutation=false
    probe_reason="$reason"
    exit_code=3
    if [[ "$reason" == namespaced-active ]]; then
        probe_reason=namespaced-active
    elif [[ "$LEGACY_DISPOSITION" == owned-by-current-cell || "$LEGACY_DISPOSITION" == owned-by-other-cell ]]; then
        probe_reason=legacy-owned-by-other-cell
    elif [[ "$status" == ready && "$reason" == activation-required ]]; then
        probe_reason=namespaced-requested
    elif [[ "$status" == provenance-blocked &&
            "$POLICY_STATE" == missing &&
            "$POLICY_ENABLED" == false &&
            "$POLICY_REASON" == policy-default-false &&
            -z "$LEGACY_TOMBSTONE_PATH" &&
            "$LEGACY_DISPOSITION" == active ]]; then
        allow_mutation=true
        probe_reason=legacy-active
        exit_code=0
    elif [[ "$status" == migration-required ]]; then
        allow_mutation=true
        probe_reason=migration-required
        exit_code=0
    elif [[ "$status" == ready && "$actual_mode" == legacy ]]; then
        allow_mutation=true
        probe_reason=legacy-active
        exit_code=0
    fi

    emit_status_result "$desired_mode" "$actual_mode" "$status" "$runtime_root" \
        "$context_path" "$activation_path" "$activation_generation" "$install_generation" "$reason" \
        "$allow_mutation" "$probe_reason"
    printf '\n'
    return "$exit_code"
}

. "$SCRIPT_DIR/guest-environment.sh"

ACTION="${1:-}"
[[ "$ACTION" == guest-register || "$ACTION" == guest-status || "$ACTION" == source-id || "$ACTION" == resolve || "$ACTION" == validate || "$ACTION" == stamp || "$ACTION" == activation-cas || "$ACTION" == snapshot-stamp || "$ACTION" == snapshot-validate || "$ACTION" == slot-provision || "$ACTION" == slot-release || "$ACTION" == slot-validate || "$ACTION" == slot-complete || "$ACTION" == slot-completion-validate || "$ACTION" == slot-cutover || "$ACTION" == status || "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication || "$ACTION" == probe-legacy ]] ||
    fail "Usage: installation-context.sh {guest-register|guest-status|source-id|resolve|validate|stamp|activation-cas|snapshot-stamp|snapshot-validate|slot-provision|slot-validate|slot-release|slot-complete|slot-completion-validate|slot-cutover|status|deployment-status|probe-plugin-publication|probe-legacy} [options]"
shift

SOURCE_JSON=""
DISTRIBUTION=""
DISTRIBUTION_SUPPLIED=false
SOURCE_FILE=""
MARKETPLACE_KEY=""
PLUGIN_ID=""
PAYLOAD_ROOT=""
COPILOT_HOME="${COPILOT_HOME:-${HOME}/.copilot}"
PROJECT_ROOT=""
DURABLE_HOME="${COPILOT_EXTENSIONS_DURABLE_HOME:-${HOME}/.copilot-extensions}"
DURABLE_HOME_SUPPLIED=false
RESERVATION_ROOT=""
EXPECTED_RESERVATION_GENERATION=""
EXPECTED_RESERVATION_SHA256=""
CONTEXT=""
CONTEXT_SUPPLIED=false
EXPECTED_MARKETPLACE_ID=""
EXPECTED_PLUGIN_ID=""
EXPECTED_PAYLOAD_ROOT=""
EXPECTED_PAYLOAD_VERSION=""
EXPECTED_PAYLOAD_ROOT_SUPPLIED=false
EXPECTED_PAYLOAD_VERSION_SUPPLIED=false
EXPECTED_CELL_ROOT=""
PAYLOAD_VERSION=""
PAYLOAD_ORIGIN=""
PAYLOAD_ORIGIN_RECEIPT=""
EXPECTED_NAMESPACE_GENERATION=""
EXPECTED_INSTALL_GENERATION=""
EXPECTED_ACTIVATION_GENERATION=""
EXPECTED_CURRENT_VERSION=""
EXPECTED_CURRENT_VERSION_SUPPLIED=false
EXPECT_CURRENT_ABSENT=false
SNAPSHOT_ID=""
RUNTIME_VERSION=""
NAMESPACE_STATE="active"
INSTALL_STATE="active"
ACTIVATION_MODE=""
ACTIVATION_STATE=""
LEGACY_DISPOSITION=""
LEGACY_ROOT=""
LEGACY_PROBE_JSON='{"declared":false,"result":"unknown","checkedAt":null}'
LEGACY_PROBE_FILE=""
LEGACY_PROBE_JSON_SUPPLIED=false
LEGACY_PROBE_FILE_SUPPLIED=false
POLICY_PATH=""

while (($#)); do
    case "$1" in
        --distribution) need_value "$@"; DISTRIBUTION="$2"; DISTRIBUTION_SUPPLIED=true; shift 2 ;;
        --source-json) need_value "$@"; SOURCE_JSON="$2"; shift 2 ;;
        --source-file) need_value "$@"; SOURCE_FILE="$2"; shift 2 ;;
        --marketplace-key) need_value "$@"; MARKETPLACE_KEY="$2"; shift 2 ;;
        --plugin-id) need_value "$@"; PLUGIN_ID="$2"; shift 2 ;;
        --payload-root) need_value "$@"; PAYLOAD_ROOT="$2"; shift 2 ;;
        --copilot-home) need_value "$@"; COPILOT_HOME="$2"; shift 2 ;;
        --project-root) need_value "$@"; PROJECT_ROOT="$2"; shift 2 ;;
        --durable-home) need_value "$@"; DURABLE_HOME="$2"; DURABLE_HOME_SUPPLIED=true; shift 2 ;;
        --reservation-root) need_value "$@"; RESERVATION_ROOT="$2"; shift 2 ;;
        --expected-reservation-generation) need_value "$@"; EXPECTED_RESERVATION_GENERATION="$2"; shift 2 ;;
        --expected-reservation-sha256) need_value "$@"; EXPECTED_RESERVATION_SHA256="$2"; shift 2 ;;
        --context) need_value "$@"; CONTEXT="$2"; CONTEXT_SUPPLIED=true; shift 2 ;;
        --expected-marketplace-id) need_value "$@"; EXPECTED_MARKETPLACE_ID="$2"; shift 2 ;;
        --expected-plugin-id) need_value "$@"; EXPECTED_PLUGIN_ID="$2"; shift 2 ;;
        --expected-payload-root) need_value "$@"; EXPECTED_PAYLOAD_ROOT="$2"; EXPECTED_PAYLOAD_ROOT_SUPPLIED=true; shift 2 ;;
        --expected-payload-version) need_value "$@"; EXPECTED_PAYLOAD_VERSION="$2"; EXPECTED_PAYLOAD_VERSION_SUPPLIED=true; shift 2 ;;
        --expected-cell-root) need_value "$@"; EXPECTED_CELL_ROOT="$2"; shift 2 ;;
        --payload-version) need_value "$@"; PAYLOAD_VERSION="$2"; shift 2 ;;
        --payload-origin) need_value "$@"; PAYLOAD_ORIGIN="$2"; shift 2 ;;
        --payload-origin-receipt) need_value "$@"; PAYLOAD_ORIGIN_RECEIPT="$2"; shift 2 ;;
        --expected-namespace-generation) need_value "$@"; EXPECTED_NAMESPACE_GENERATION="$2"; shift 2 ;;
        --expected-install-generation) need_value "$@"; EXPECTED_INSTALL_GENERATION="$2"; shift 2 ;;
        --expected-activation-generation) need_value "$@"; EXPECTED_ACTIVATION_GENERATION="$2"; shift 2 ;;
        --expected-current-version) need_value "$@"; EXPECTED_CURRENT_VERSION="$2"; EXPECTED_CURRENT_VERSION_SUPPLIED=true; shift 2 ;;
        --expect-current-absent) EXPECT_CURRENT_ABSENT=true; shift ;;
        --snapshot-id) need_value "$@"; SNAPSHOT_ID="$2"; shift 2 ;;
        --runtime-version) need_value "$@"; RUNTIME_VERSION="$2"; shift 2 ;;
        --namespace-state) need_value "$@"; NAMESPACE_STATE="$2"; shift 2 ;;
        --install-state) need_value "$@"; INSTALL_STATE="$2"; shift 2 ;;
        --activation-mode) need_value "$@"; ACTIVATION_MODE="$2"; shift 2 ;;
        --activation-state) need_value "$@"; ACTIVATION_STATE="$2"; shift 2 ;;
        --legacy-disposition) need_value "$@"; LEGACY_DISPOSITION="$2"; shift 2 ;;
        --legacy-root) need_value "$@"; LEGACY_ROOT="$2"; shift 2 ;;
        --legacy-probe-json) need_value "$@"; LEGACY_PROBE_JSON="$2"; LEGACY_PROBE_JSON_SUPPLIED=true; shift 2 ;;
        --legacy-probe-file) need_value "$@"; LEGACY_PROBE_FILE="$2"; LEGACY_PROBE_FILE_SUPPLIED=true; shift 2 ;;
        --policy-path) need_value "$@"; POLICY_PATH="$2"; shift 2 ;;
        *) fail "Unknown option '$1'." ;;
    esac
done

if [[ "$ACTION" == guest-register ]]; then guest_register_environment; exit 0; fi
if [[ "$ACTION" == guest-status ]]; then guest_environment_status; exit "$?"; fi

[[ -z "$SOURCE_JSON" || -z "$SOURCE_FILE" ]] ||
    fail "Specify only one of --source-json and --source-file."
[[ "$LEGACY_PROBE_JSON_SUPPLIED" != true || "$LEGACY_PROBE_FILE_SUPPLIED" != true ]] ||
    fail "Specify only one of --legacy-probe-json and --legacy-probe-file."
if [[ "$ACTION" != slot-cutover &&
      ( "$EXPECTED_CURRENT_VERSION_SUPPLIED" == true ||
        "$EXPECT_CURRENT_ABSENT" == true ) ]]; then
    fail "--expected-current-version and --expect-current-absent are valid only for slot-cutover."
fi
if [[ "$ACTION" == slot-provision ||
      "$ACTION" == slot-validate ||
      "$ACTION" == slot-complete ||
      "$ACTION" == slot-completion-validate ||
      "$ACTION" == slot-cutover ]]; then
    if [[ "$EXPECTED_PAYLOAD_ROOT_SUPPLIED" == true && -z "$EXPECTED_PAYLOAD_ROOT" ]]; then
        fail "Expected snapshot payload root must be absolute."
    fi
    if [[ "$EXPECTED_PAYLOAD_VERSION_SUPPLIED" == true &&
          -z "${EXPECTED_PAYLOAD_VERSION//[[:space:]]/}" ]]; then
        fail "Expected snapshot payload version must be a non-empty string."
    fi
elif [[ "$EXPECTED_PAYLOAD_VERSION_SUPPLIED" == true ]]; then
    fail "--expected-payload-version is valid only for runtime slot actions."
fi
if [[ "$ACTION" == slot-complete ||
      "$ACTION" == slot-completion-validate ||
      "$ACTION" == slot-cutover ]]; then
    [[ "$EXPECTED_PAYLOAD_ROOT_SUPPLIED" == true ]] ||
        fail "$ACTION requires --expected-payload-root."
    [[ "$EXPECTED_PAYLOAD_VERSION_SUPPLIED" == true ]] ||
        fail "$ACTION requires --expected-payload-version."
fi
if [[ "$EXPECTED_PAYLOAD_ROOT_SUPPLIED" == true &&
      "$ACTION" != resolve &&
      "$ACTION" != validate &&
      "$ACTION" != slot-provision &&
      "$ACTION" != slot-validate &&
      "$ACTION" != slot-complete &&
      "$ACTION" != slot-completion-validate &&
      "$ACTION" != slot-cutover &&
      "$ACTION" != status &&
      "$ACTION" != deployment-status &&
      "$ACTION" != probe-plugin-publication &&
      "$ACTION" != probe-legacy ]]; then
    fail "--expected-payload-root is not valid for $ACTION."
fi
if [[ -n "$SOURCE_JSON" ]]; then
    if [[ "$ACTION" == status || "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication || "$ACTION" == probe-legacy ]]; then
        SOURCE_FILE="@SOURCE_JSON"
    else
        SOURCE_FILE="$(mktemp "${TMPDIR:-/tmp}/installation-context-source.XXXXXX")"
        TEMP_FILES+=("$SOURCE_FILE")
        printf '%s' "$SOURCE_JSON" >"$SOURCE_FILE"
    fi
fi
if [[ -n "$LEGACY_PROBE_FILE" ]]; then
    canonical_path_into LEGACY_PROBE_FILE "$LEGACY_PROBE_FILE" true || exit $?
elif [[ "$ACTION" == status || "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication || "$ACTION" == probe-legacy || "$ACTION" == activation-cas ]]; then
    LEGACY_PROBE_FILE="@LEGACY_PROBE_JSON"
fi

if ! is_absolute "$COPILOT_HOME" || ! is_absolute "$DURABLE_HOME"; then
    fail "--copilot-home and --durable-home must be absolute."
fi
canonical_path_into COPILOT_HOME "$COPILOT_HOME" || exit $?
canonical_path_into DURABLE_HOME "$DURABLE_HOME" || exit $?
if [[ -n "$PROJECT_ROOT" ]]; then
    canonical_path_into PROJECT_ROOT "$PROJECT_ROOT" true || exit $?
fi
if [[ -n "$POLICY_PATH" ]]; then
    is_absolute "$POLICY_PATH" || fail "--policy-path must be absolute."
    canonical_path_into POLICY_PATH "$POLICY_PATH" || exit $?
fi

if [[ "$ACTION" == source-id ]]; then
    [[ -n "$SOURCE_FILE" ]] || fail "source-id requires --source-json or --source-file."
    normalize_source "$SOURCE_FILE" ""
    derive_identity "${MARKETPLACE_KEY:-marketplace}"
    emit_source_identity
    exit 0
fi

if [[ "$ACTION" == slot-release ]]; then
    release_runtime_slot
    exit 0
fi

if [[ "$ACTION" != activation-cas &&
      "$ACTION" != snapshot-stamp &&
      "$ACTION" != snapshot-validate &&
      "$ACTION" != slot-provision &&
      "$ACTION" != slot-validate &&
      "$ACTION" != slot-complete &&
      "$ACTION" != slot-completion-validate &&
      "$ACTION" != slot-cutover ]]; then
    CONTEXT="${CONTEXT:-${COPILOT_EXTENSIONS_CONTEXT:-}}"
fi
if [[ "$ACTION" == validate ]]; then
    [[ -n "$CONTEXT" ]] || fail "validate requires --context or COPILOT_EXTENSIONS_CONTEXT."
    validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "${EXPECTED_PAYLOAD_ROOT:-$PAYLOAD_ROOT}" "$EXPECTED_CELL_ROOT"
    printf '%s\n' "$CONTEXT_JSON"
    exit 0
fi

if [[ "$ACTION" == snapshot-validate ]]; then
    validate_snapshot_provenance \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$SNAPSHOT_ID"
    printf '%s\n' "$SNAPSHOT_JSON"
    exit 0
fi

if [[ "$ACTION" == snapshot-stamp ]]; then
    stamp_snapshot_provenance
    exit 0
fi

if [[ "$ACTION" == slot-validate ]]; then
    validate_runtime_slot_ownership \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$SNAPSHOT_ID" "$RUNTIME_VERSION" \
        "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION"
    printf '%s\n' "$SLOT_JSON"
    exit 0
fi

if [[ "$ACTION" == slot-provision ]]; then
    provision_runtime_slot
    exit 0
fi

if [[ "$ACTION" == slot-completion-validate ]]; then
    validate_runtime_slot_completion \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$EXPECTED_PLUGIN_ID" \
        "$EXPECTED_PAYLOAD_ROOT" "$EXPECTED_PAYLOAD_VERSION" \
        "$SNAPSHOT_ID" "$RUNTIME_VERSION"
    printf '%s\n' "$COMPLETION_JSON"
    exit 0
fi

if [[ "$ACTION" == slot-complete ]]; then
    complete_runtime_slot
    exit 0
fi

if [[ "$ACTION" == slot-cutover ]]; then
    cutover_runtime_slot
    exit 0
fi

if [[ "$ACTION" == status || "$ACTION" == deployment-status || "$ACTION" == probe-plugin-publication || "$ACTION" == probe-legacy ]]; then
    [[ -n "$LEGACY_ROOT" ]] || fail "$ACTION requires --legacy-root."
    is_absolute "$LEGACY_ROOT" || fail "--legacy-root must be absolute."
    canonical_path_into LEGACY_ROOT "$LEGACY_ROOT" || exit $?
    if [[ -z "$CONTEXT" ]]; then
        PAYLOAD_ROOT="${PAYLOAD_ROOT:-${COPILOT_PLUGIN_ROOT:-}}"
        [[ -n "$PAYLOAD_ROOT" ]] || fail "$ACTION requires --payload-root, --context, or COPILOT_PLUGIN_ROOT."
        is_absolute "$PAYLOAD_ROOT" || fail "The payload root must be absolute."
        canonical_path_into PAYLOAD_ROOT "$PAYLOAD_ROOT" true || exit $?
        [[ -d "$PAYLOAD_ROOT" ]] || fail "The payload root must be an existing directory: $PAYLOAD_ROOT"
        if [[ -n "${COPILOT_PLUGIN_ROOT:-}" ]]; then
            is_absolute "$COPILOT_PLUGIN_ROOT" || fail "COPILOT_PLUGIN_ROOT must be absolute."
            paths_equal "$PAYLOAD_ROOT" "$COPILOT_PLUGIN_ROOT" ||
                fail "COPILOT_PLUGIN_ROOT conflicts with --payload-root."
        fi
    fi
    run_status_action
    exit $?
fi

if [[ "$ACTION" == activation-cas ]]; then
    activation_cas
    exit 0
fi

if [[ "$ACTION" == resolve && -n "$CONTEXT" ]]; then
    payload_expectation="${EXPECTED_PAYLOAD_ROOT:-${PAYLOAD_ROOT:-${COPILOT_PLUGIN_ROOT:-}}}"
    plugin_expectation="${PLUGIN_ID:-$EXPECTED_PLUGIN_ID}"
    [[ -n "$plugin_expectation" ]] ||
        fail "resolve with an explicit context requires an expected plugin id."
    [[ -n "$payload_expectation" || -n "$EXPECTED_MARKETPLACE_ID" || -n "$EXPECTED_CELL_ROOT" ]] ||
        fail "resolve with an explicit context requires an expected payload, marketplace, or cell identity."
    validate_context_receipt \
        "$CONTEXT" "$DURABLE_HOME" "$EXPECTED_MARKETPLACE_ID" "$plugin_expectation" \
        "$payload_expectation" "$EXPECTED_CELL_ROOT"
    CONTEXT_JSON="${CONTEXT_JSON/\"action\":\"validate\"/\"action\":\"resolve\"}"
    printf '%s\n' "$CONTEXT_JSON"
    exit 0
fi

PAYLOAD_ROOT="${PAYLOAD_ROOT:-${COPILOT_PLUGIN_ROOT:-}}"
[[ -n "$PAYLOAD_ROOT" ]] || fail "$ACTION requires --payload-root or COPILOT_PLUGIN_ROOT."
is_absolute "$PAYLOAD_ROOT" || fail "The payload root must be absolute."
canonical_path_into PAYLOAD_ROOT "$PAYLOAD_ROOT" true || exit $?
[[ -d "$PAYLOAD_ROOT" ]] || fail "The payload root must be an existing directory: $PAYLOAD_ROOT"
if [[ -n "${COPILOT_PLUGIN_ROOT:-}" ]]; then
    is_absolute "$COPILOT_PLUGIN_ROOT" || fail "COPILOT_PLUGIN_ROOT must be absolute."
    paths_equal "$PAYLOAD_ROOT" "$COPILOT_PLUGIN_ROOT" ||
        fail "COPILOT_PLUGIN_ROOT conflicts with --payload-root."
fi

if [[ -n "$SOURCE_FILE" ]]; then
    [[ -n "$PLUGIN_ID" ]] || fail "Explicit source resolution requires --plugin-id."
    normalize_source "$SOURCE_FILE" ""
    EVIDENCE_PLUGIN_ID="$PLUGIN_ID"
    EVIDENCE_READABLE_NAME="${MARKETPLACE_KEY:-marketplace}"
else
    resolve_installed_evidence "$PAYLOAD_ROOT" "$COPILOT_HOME" "$PROJECT_ROOT"
    if [[ "$EVIDENCE_FOUND" != true ]]; then
        resolve_directory_evidence "$PAYLOAD_ROOT" "$PLUGIN_ID" "$COPILOT_HOME" "$PROJECT_ROOT"
    fi
    if [[ "$EVIDENCE_FOUND" != true ]]; then
        fail "Cannot establish marketplace provenance for payload '$PAYLOAD_ROOT'. Supply an explicit source descriptor for management/development mode."
    fi
    [[ -z "$PLUGIN_ID" || "$PLUGIN_ID" == "$EVIDENCE_PLUGIN_ID" ]] ||
        fail "Expected plugin '$PLUGIN_ID', payload evidence identifies '$EVIDENCE_PLUGIN_ID'."
fi

assert_plugin_id "$EVIDENCE_PLUGIN_ID"
derive_identity "$EVIDENCE_READABLE_NAME"
find_existing_source "$DURABLE_HOME" "$SOURCE_FINGERPRINT" "$MARKETPLACE_ID"
if [[ "$EXISTING_JSON" =~ \"sameId\":false || "$EXISTING_JSON" =~ \"locatorMatch\":false ]]; then
    fail "Source '$SOURCE_FINGERPRINT' already owns another cell/locator; explicit rebind or new-cell intent is required."
fi
if [[ "$ACTION" == stamp ]]; then
    [[ -n "$EXPECTED_NAMESPACE_GENERATION" ]] ||
        fail "stamp requires --expected-namespace-generation."
    [[ -n "$EXPECTED_INSTALL_GENERATION" ]] ||
        fail "stamp requires --expected-install-generation."
    stamp_context
else
    emit_resolved_context "$PAYLOAD_ROOT" "$DURABLE_HOME"
fi
