#!/usr/bin/env bash
set -euo pipefail

_BOOTSTRAP_KIT=""
trap '[[ -z ${_BOOTSTRAP_KIT:-} ]] || rm -rf -- "$_BOOTSTRAP_KIT"' EXIT

main() {
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
    GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX GIT_CEILING_DIRECTORIES \
    GIT_DISCOVERY_ACROSS_FILESYSTEM GIT_SHALLOW_FILE GIT_GRAFT_FILE \
    GIT_REPLACE_REF_BASE GIT_CONFIG GIT_NAMESPACE GIT_QUARANTINE_PATH

local root=$HOME/.copilot-extensions
local srcroot=""
local srcroot_explicit=false
local repo=${HARNESS_REPO:-}
local knowledge=${KNOWLEDGE_REPO:-}
local promoted_footprint=${COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT:-}
local feed_proxy=${COPILOT_EXTENSIONS_FEED_PROXY:-}
local toolchain_config=${COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG:-}
local revision=main
local flags=()
local cleanup=false
local force_new=false
while (($#)); do
    case "$1" in
        --root) root=${2:?missing root}; shift 2 ;;
        --srcroot) srcroot=${2:?missing srcroot}; srcroot_explicit=true; shift 2 ;;
        --repo) repo=${2:?missing repo}; shift 2 ;;
        --knowledge-repo) knowledge=${2:?missing knowledge repo}; shift 2 ;;
        --promoted-footprint) promoted_footprint=${2:?missing promoted footprint}; shift 2 ;;
        --feed-proxy) feed_proxy=${2:?missing feed proxy URL}; shift 2 ;;
        --toolchain-config) toolchain_config=${2:?missing toolchain config}; shift 2 ;;
        --bootstrap-revision) revision=${2:?missing bootstrap revision}; shift 2 ;;
        --stage) flags+=("$1"); shift ;;
        --force-new-footprint) force_new=true; shift ;;
        --clear-trial) flags+=("$1"); cleanup=true; shift ;;
        *) printf 'Unknown bootstrap option: %s\n' "$1" >&2; exit 2 ;;
    esac
done
[[ $revision == main || $revision =~ ^[0-9a-f]{40}$ ]] || exit 2

# This entry also runs from stdin, before any adjacent helpers are available.
local profile=$HOME
case "$OSTYPE" in
    msys*|cygwin*) profile=$(cygpath -u "${USERPROFILE:?missing user profile}") ;;
esac
[[ $profile == /* && -d $profile ]] || { printf 'Invalid user profile\n' >&2; exit 1; }
local policy_dir="$profile/.copilot-extensions"
local policy="$policy_dir/install-footprint"
footprint_mode() {
    local value
    if [[ -L $policy_dir || ( -e $policy_dir && ( ! -d $policy_dir || ! -x $policy_dir ) ) ||
          -L $policy || ( -e $policy && ! -f $policy ) ]]; then
        printf 'Invalid footprint selector path: %s\n' "$policy" >&2; return 1
    fi
    if [[ ! -e $policy ]]; then printf 'legacy'; return; fi
    for value in new legacy; do
        if cmp -s "$policy" <(printf '%s\n' "$value") || cmp -s "$policy" <(printf '%s' "$value") ||
           cmp -s "$policy" <(printf '%s\r\n' "$value"); then
            printf '%s' "$value"; return
        fi
    done
    printf 'Invalid or unreadable footprint selector: %s\n' "$policy" >&2; return 1
}
local mode
mode=$(footprint_mode)
if [[ $mode != new ]]; then
    if ! "$force_new"; then
        printf 'New footprint not enabled in %s. Use --force-new-footprint to opt in.\n' "$policy" >&2
        exit 1
    fi
    (
        umask 077
        mkdir -p -- "$policy_dir"
        tmp=$(mktemp "$policy_dir/.install-footprint.XXXXXXXX")
        trap 'rm -f -- "$tmp"' EXIT
        printf 'new\n' > "$tmp"
        footprint_mode >/dev/null
        mv -f -- "$tmp" "$policy"
    )
    [[ $(footprint_mode) == new ]] || { printf 'Footprint opt-in not confirmed\n' >&2; exit 1; }
fi

expand_path() {
    local value=$1
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    if [[ $value == "~" ]]; then
        printf '%s' "$profile"
    elif [[ $value == "~/"* || $value == "~\\"* ]]; then
        printf '%s/%s' "$profile" "${value:2}"
    elif [[ $value == /* || $value =~ ^[A-Za-z]:[/\\] ]]; then
        printf '%s' "$value"
    else
        printf '%s/%s' "$PWD" "$value"
    fi
}

valid_feed_url() {
    local url=$1
    [[ ${#url} -le 2048 && $url =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~:/+-]*)?$ ]]
}

read_toolchain_values() {
    local tc_file=$1
    if [[ -L $tc_file || ! -f $tc_file ]]; then
        printf 'Toolchain configuration must be an ordinary file: %s\n' "$tc_file" >&2; exit 2
    fi
    local size
    size=$(wc -c < "$tc_file")
    if (( size > 16384 )); then
        printf 'Toolchain configuration exceeds 16384 bytes\n' >&2; exit 2
    fi
    LC_ALL=C awk '
        { if ($0 ~ /[^ -~\t\r]/) exit 1; sub(/\r$/, "") }
        /^[[:space:]]*(#.*)?$/ { next }
        {
            equal = index($0, "=")
            key = substr($0, 1, equal - 1); value = substr($0, equal + 1)
            if (!equal || seen[key]++ || key !~ /^(schema|python_index_url|python_install_mirror|uv_install_mirror|npm_registry)$/) exit 1
            if (key == "schema") { if (value != "1") exit 1 }
            else {
                if (length(value) > 2048 || value !~ /^https:\/\/[A-Za-z0-9.-]+(:[0-9]+)?(\/[A-Za-z0-9._~:\/+-]*)?$/) exit 1
                count++
                print key "=" value
            }
        }
        END { if (!seen["schema"] || !count) exit 1 }
    ' "$tc_file" || { printf 'Malformed or unsupported toolchain configuration\n' >&2; exit 2; }
}

read_yaml_srcroot() {
    local cfg=$1
    [[ ! -L $cfg && -f $cfg ]] || return 0
    local size
    size=$(wc -c < "$cfg")
    (( size <= 65536 )) || return 0
    LC_ALL=C awk '
        function hexval(s,   i, c, n, d) {
            n = 0
            for (i = 1; i <= length(s); i++) {
                c = substr(s, i, 1)
                d = index("0123456789abcdef", tolower(c)) - 1
                if (d < 0) return -1
                n = n * 16 + d
            }
            return n
        }
        function utf8(cp) {
            if (cp < 128) return sprintf("%c", cp)
            if (cp < 2048) return sprintf("%c%c", 192 + int(cp / 64), 128 + (cp % 64))
            if (cp < 65536) return sprintf("%c%c%c", 224 + int(cp / 4096), 128 + (int(cp / 64) % 64), 128 + (cp % 64))
            return sprintf("%c%c%c%c", 240 + int(cp / 262144), 128 + (int(cp / 4096) % 64), 128 + (int(cp / 64) % 64), 128 + (cp % 64))
        }
        function decode_quoted(raw,   inner, i, n, ch, esc, out, cp, low) {
            sub(/^[[:space:]]+/, "", raw); sub(/[[:space:]]+$/, "", raw)
            if (length(raw) >= 2 && substr(raw, 1, 1) == "\"" && substr(raw, length(raw), 1) == "\"") {
                inner = substr(raw, 2, length(raw) - 2)
                out = ""; i = 1; n = length(inner)
                while (i <= n) {
                    ch = substr(inner, i, 1)
                    if (ch != "\\") { out = out ch; i++; continue }
                    i++; if (i > n) break
                    esc = substr(inner, i, 1)
                    if (esc == "\"" || esc == "\\" || esc == "/") { out = out esc; i++ }
                    else if (esc == "b") { out = out "\b"; i++ }
                    else if (esc == "f") { out = out "\f"; i++ }
                    else if (esc == "n") { out = out "\n"; i++ }
                    else if (esc == "r") { out = out "\r"; i++ }
                    else if (esc == "t") { out = out "\t"; i++ }
                    else if (esc == "u" && i + 4 <= n) {
                        cp = hexval(substr(inner, i + 1, 4)); i += 5
                        if (cp >= 55296 && cp <= 56319 && substr(inner, i, 2) == "\\u" && i + 5 <= n) {
                            low = hexval(substr(inner, i + 2, 4))
                            if (low >= 56320 && low <= 57343) { cp = 65536 + (cp - 55296) * 1024 + (low - 56320); i += 6 }
                        }
                        if (cp >= 0) out = out utf8(cp)
                    } else { out = out esc; i++ }
                }
                return out
            }
            if (length(raw) >= 2 && substr(raw, 1, 1) == "'"'"'" && substr(raw, length(raw), 1) == "'"'"'") {
                inner = substr(raw, 2, length(raw) - 2)
                gsub(/'"''"'/, "'"'"'", inner)
                return inner
            }
            return raw
        }
        { sub(/\r$/, ""); sub(/[[:space:]]+#.*$/, "") }
        /^[[:space:]]*(#.*)?$/ { next }
        /^srcroot[[:space:]]*:/ {
            val = $0; sub(/^srcroot[[:space:]]*:[[:space:]]*/, "", val)
            val = decode_quoted(val)
            if (val != "") { print val; exit }
        }
        /^source_roots[[:space:]]*:/ {
            val = $0; sub(/^source_roots[[:space:]]*:[[:space:]]*/, "", val)
            if (val ~ /^\[/) {
                sub(/^\[[[:space:]]*/, "", val); sub(/[,\]].*$/, "", val)
                val = decode_quoted(val)
                if (val != "") { print val; exit }
            }
            in_list = 1; next
        }
        in_list {
            if ($0 ~ /^[[:space:]]*-[[:space:]]+/) {
                val = $0; sub(/^[[:space:]]*-[[:space:]]+/, "", val)
                val = decode_quoted(val)
                if (val != "") { print val; exit }
                in_list = 0
            } else if ($0 !~ /^[[:space:]]/) {
                in_list = 0
            }
        }
    ' "$cfg"
}

read_receipt_field() {
    local receipt=$1 field=$2
    [[ ! -L $receipt && -f $receipt ]] || return 0
    local size
    size=$(wc -c < "$receipt")
    (( size <= 65536 )) || return 0
    LC_ALL=C awk -v key="$field" '
        function hexval(s,   i, c, n, d) {
            n = 0
            for (i = 1; i <= length(s); i++) {
                c = substr(s, i, 1)
                d = index("0123456789abcdef", tolower(c)) - 1
                if (d < 0) return -1
                n = n * 16 + d
            }
            return n
        }
        function utf8(cp) {
            if (cp < 128) return sprintf("%c", cp)
            if (cp < 2048) return sprintf("%c%c", 192 + int(cp / 64), 128 + (cp % 64))
            if (cp < 65536) return sprintf("%c%c%c", 224 + int(cp / 4096), 128 + (int(cp / 64) % 64), 128 + (cp % 64))
            return sprintf("%c%c%c%c", 240 + int(cp / 262144), 128 + (int(cp / 4096) % 64), 128 + (int(cp / 64) % 64), 128 + (cp % 64))
        }
        function decode_json_string(raw,   i, n, ch, esc, out, cp, low) {
            out = ""; i = 1; n = length(raw)
            while (i <= n) {
                ch = substr(raw, i, 1)
                if (ch != "\\") { out = out ch; i++; continue }
                i++
                if (i > n) break
                esc = substr(raw, i, 1)
                if (esc == "\"" || esc == "\\" || esc == "/") { out = out esc; i++ }
                else if (esc == "b") { out = out "\b"; i++ }
                else if (esc == "f") { out = out "\f"; i++ }
                else if (esc == "n") { out = out "\n"; i++ }
                else if (esc == "r") { out = out "\r"; i++ }
                else if (esc == "t") { out = out "\t"; i++ }
                else if (esc == "u" && i + 4 <= n) {
                    cp = hexval(substr(raw, i + 1, 4))
                    i += 5
                    if (cp >= 55296 && cp <= 56319 && substr(raw, i, 2) == "\\u" && i + 5 <= n) {
                        low = hexval(substr(raw, i + 2, 4))
                        if (low >= 56320 && low <= 57343) {
                            cp = 65536 + (cp - 55296) * 1024 + (low - 56320)
                            i += 6
                        }
                    }
                    if (cp >= 0) out = out utf8(cp)
                } else { out = out esc; i++ }
            }
            return out
        }
        { buf = buf $0 }
        END {
            pat = "\"" key "\"[[:space:]]*:[[:space:]]*\"([^\"]|\\\\.)*\""
            if (match(buf, pat)) {
                val = substr(buf, RSTART, RLENGTH)
                sub(/^[^:]*:[[:space:]]*"/, "", val)
                sub(/"$/, "", val)
                val = decode_json_string(val)
                if (val != "") print val
            }
        }
    ' "$receipt"
}

prompt_tty() {
    local message=$1 answer=""
    printf '%s' "$message" >/dev/tty 2>/dev/null || printf '%s' "$message"
    if [[ -t 0 ]]; then
        IFS= read -r answer || true
    elif [[ -r /dev/tty ]]; then
        IFS= read -r answer </dev/tty || true
    fi
    printf '%s' "$answer"
}

local headless=false
if [[ ! -t 1 || -n ${SSH_CONNECTION:-}${SSH_CLIENT:-}${SSH_TTY:-}${COPILOT_AGENT_SESSION_ID:-} ]]; then
    headless=true
fi
local can_prompt=false
if ! "$headless" && { [[ -t 0 ]] || [[ -r /dev/tty && -w /dev/tty ]]; }; then
    can_prompt=true
fi

local has_registered_harness=false
local existing_srcroot=""
local receipt_path="$root/registry/footprint.json"
if [[ -n $(read_receipt_field "$receipt_path" default_project) ]]; then
    has_registered_harness=true
fi
existing_srcroot=$(read_receipt_field "$receipt_path" srcroot)
if [[ -z $existing_srcroot ]]; then
    existing_srcroot=$(read_yaml_srcroot "$root/registry/config.yaml")
fi
if [[ -z $existing_srcroot ]]; then
    existing_srcroot=$(read_yaml_srcroot "$profile/.agent-worktrees/config.yaml") # footprint-path: allow legacy-srcroot-fallback
fi

if ! "$cleanup"; then
    if [[ -z $repo ]] && ! "$has_registered_harness" && "$can_prompt"; then
        local entered_repo
        entered_repo=$(prompt_tty 'Target harness repository (GitHub owner/repo, HTTPS URL, local path, or Enter for Worktree Manager only): ')
        entered_repo=${entered_repo#"${entered_repo%%[![:space:]]*}"}
        entered_repo=${entered_repo%"${entered_repo##*[![:space:]]}"}
        [[ -z $entered_repo ]] || repo=$entered_repo
    fi
    if [[ -n $repo ]]; then
        if [[ $repo == "~" || $repo == "~/"* ]]; then
            repo=$(expand_path "$repo")
        fi
        if [[ -d $repo ]]; then
            repo=$(cd -- "$repo" && pwd -P)
        fi
    fi
    if ! "$srcroot_explicit"; then
        if [[ -n $existing_srcroot ]]; then
            srcroot=$(expand_path "$existing_srcroot")
            if ! "$headless"; then
                printf 'Using configured source root: %s\n' "$srcroot"
            fi
        else
            local default_srcroot="$profile/src"
            if [[ -n $repo && -d $repo ]]; then
                local repo_parent
                repo_parent=$(dirname -- "$repo")
                if [[ $repo_parent != "/" && $repo_parent != "$profile" ]]; then
                    default_srcroot=$repo_parent
                fi
            fi
            if "$can_prompt"; then
                local entered_srcroot
                entered_srcroot=$(prompt_tty "Source root directory for repositories [$default_srcroot]: ")
                entered_srcroot=${entered_srcroot#"${entered_srcroot%%[![:space:]]*}"}
                entered_srcroot=${entered_srcroot%"${entered_srcroot##*[![:space:]]}"}
                if [[ -n $entered_srcroot ]]; then
                    srcroot=$(expand_path "$entered_srcroot")
                else
                    srcroot=$default_srcroot
                fi
            else
                srcroot=$default_srcroot
            fi
        fi
    else
        srcroot=$(expand_path "$srcroot")
    fi
else
    if [[ -z $srcroot ]]; then
        srcroot="$profile/src"
    else
        srcroot=$(expand_path "$srcroot")
    fi
fi

local tc_index="" tc_python="" tc_uv="" tc_npm=""
local effective_toolchain=""
if ! "$cleanup"; then
    if [[ -n $feed_proxy ]]; then
        if ! valid_feed_url "$feed_proxy"; then
            printf 'Feed proxy must be a plain HTTPS URL without credentials, query strings, or fragments\n' >&2
            exit 2
        fi
        tc_index=$feed_proxy
    fi
    local tc_lines="" tc_key="" tc_val=""
    if [[ -n $toolchain_config ]]; then
        effective_toolchain=$(expand_path "$toolchain_config")
        tc_lines=$(read_toolchain_values "$effective_toolchain")
    elif [[ -n $repo && -d $repo && ( -e "$repo/.copilot-extensions/toolchain.conf" || -L "$repo/.copilot-extensions/toolchain.conf" ) ]]; then
        effective_toolchain="$repo/.copilot-extensions/toolchain.conf"
        tc_lines=$(read_toolchain_values "$effective_toolchain")
    fi
    if [[ -n $tc_lines ]]; then
        while IFS='=' read -r tc_key tc_val; do
            case "$tc_key" in
                python_index_url)
                    if [[ -n $tc_index && ${tc_index%/} != "${tc_val%/}" ]]; then
                        printf 'Explicit --feed-proxy conflicts with python_index_url in toolchain config\n' >&2
                        exit 2
                    fi
                    tc_index=$tc_val ;;
                python_install_mirror) tc_python=$tc_val ;;
                uv_install_mirror) tc_uv=$tc_val ;;
                npm_registry) tc_npm=$tc_val ;;
            esac
        done <<< "$tc_lines"
    fi
    local env_key env_val
    if [[ -n $tc_index || -n $tc_python ]]; then
        for env_key in UV_CONFIG_FILE UV_NO_CONFIG; do
            if [[ -n ${!env_key:-} ]]; then
                printf '%s requires explicit source reconciliation\n' "$env_key" >&2; exit 2
            fi
        done
    fi
    if [[ -n $tc_index ]]; then
        case "${PIP_CONFIG_FILE:-}" in
            nul|NUL|/dev/null) printf 'PIP_CONFIG_FILE disables native configuration\n' >&2; exit 2 ;;
        esac
        for env_key in UV_INDEX UV_EXTRA_INDEX_URL UV_FIND_LINKS UV_INSECURE_HOST UV_NO_INDEX \
            PIP_EXTRA_INDEX_URL PIP_FIND_LINKS PIP_TRUSTED_HOST PIP_NO_INDEX; do
            if [[ -n ${!env_key:-} ]]; then
                printf '%s requires explicit source reconciliation\n' "$env_key" >&2; exit 2
            fi
        done
        for env_key in UV_DEFAULT_INDEX UV_INDEX_URL PIP_INDEX_URL; do
            env_val=${!env_key:-}
            if [[ -n $env_val && ${env_val%/} != "${tc_index%/}" ]]; then
                printf '%s conflicts with selected package feed proxy (%s)\n' "$env_key" "$tc_index" >&2
                exit 2
            fi
        done
        export UV_DEFAULT_INDEX="$tc_index" PIP_INDEX_URL="$tc_index"
    fi
    if [[ -n $tc_python ]]; then
        env_val=${UV_PYTHON_INSTALL_MIRROR:-}
        if [[ -n $env_val && ${env_val%/} != "${tc_python%/}" ]]; then
            printf 'UV_PYTHON_INSTALL_MIRROR conflicts with toolchain configuration (%s)\n' "$tc_python" >&2
            exit 2
        fi
        export UV_PYTHON_INSTALL_MIRROR="$tc_python"
    fi
    if [[ -n $tc_uv ]]; then
        for env_key in UV_DOWNLOAD_URL INSTALLER_DOWNLOAD_URL UV_INSTALLER_GHE_BASE_URL; do
            if [[ -n ${!env_key:-} ]]; then
                printf '%s requires explicit source reconciliation\n' "$env_key" >&2; exit 2
            fi
        done
        env_val=${UV_INSTALLER_GITHUB_BASE_URL:-}
        if [[ -n $env_val && ${env_val%/} != "${tc_uv%/}" ]]; then
            printf 'UV_INSTALLER_GITHUB_BASE_URL conflicts with toolchain configuration (%s)\n' "$tc_uv" >&2
            exit 2
        fi
        export UV_INSTALLER_GITHUB_BASE_URL="$tc_uv"
    fi
    if [[ -n $tc_npm ]]; then
        for env_key in npm_config_registry NPM_CONFIG_REGISTRY; do
            env_val=${!env_key:-}
            if [[ -n $env_val && ${env_val%/} != "${tc_npm%/}" ]]; then
                printf '%s conflicts with toolchain configuration (%s)\n' "$env_key" "$tc_npm" >&2
                exit 2
            fi
        done
        export npm_config_registry="$tc_npm"
    fi
fi

local args=(--root "$root" --srcroot "$srcroot")
[[ -z $repo ]] || args+=(--repo "$repo")
[[ -z $knowledge ]] || args+=(--knowledge-repo "$knowledge")
[[ -z $promoted_footprint ]] || args+=(--promoted-footprint "$promoted_footprint")
[[ -z $feed_proxy ]] || args+=(--feed-proxy "$feed_proxy")
[[ -z $effective_toolchain ]] || args+=(--toolchain-config "$effective_toolchain")
if ! "$cleanup"; then
    if "$headless"; then
        export GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=never
        if [[ -n ${GH_TOKEN:-}${GITHUB_TOKEN:-} ]]; then
            export GIT_CONFIG_PARAMETERS="${GIT_CONFIG_PARAMETERS:+$GIT_CONFIG_PARAMETERS }'credential.https://github.com.helper=' 'credential.https://github.com.helper=!gh auth git-credential'"
        fi
    fi
    local selected url
    for selected in "$repo" "$knowledge"; do
        [[ -z $selected || -d $selected ]] && continue
        if [[ $selected =~ ^[[:alnum:]][[:alnum:]._-]*/[[:alnum:]][[:alnum:]._-]*$ ]]; then
            url="https://github.com/$selected.git"
        elif [[ $selected =~ ^https://(github\.com/[^/?#]+/[^/?#]+|dev\.azure\.com/[^/?#]+/[^/?#]+/_git/(_optimized/)?[^/?#]+|[a-z0-9-]+\.visualstudio\.com/(DefaultCollection/)?[^/?#]+/_git/(_optimized/)?[^/?#]+)$ ]]; then
            url=$selected
        else
            printf 'Unsupported remote repository locator\n' >&2; exit 2
        fi
        git ls-remote --exit-code "$url" HEAD >/dev/null 2>&1 || {
            printf 'Git could not read a selected repository\n' >&2; exit 1
        }
    done
fi
local driver
if [[ -n ${BASH_SOURCE[0]:-} && -f ${BASH_SOURCE[0]} ]]; then
    driver="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/driver.py"
else
    _BOOTSTRAP_KIT=$(mktemp -d)
    git -c core.hooksPath=/dev/null init -q "$_BOOTSTRAP_KIT"
    git -C "$_BOOTSTRAP_KIT" -c core.hooksPath=/dev/null fetch --quiet --depth 1 --no-tags \
        https://github.com/ThomasMichon/copilot-extensions.git "$revision"
    git -C "$_BOOTSTRAP_KIT" -c core.hooksPath=/dev/null checkout --quiet --detach FETCH_HEAD
    driver=$_BOOTSTRAP_KIT/install/new-footprint/driver.py
fi
command -v uv >/dev/null 2>&1 || {
    printf 'uv was not found on PATH. Install uv (https://docs.astral.sh/uv/getting-started/installation/) and retry; bootstrap never uses a system Python.\n' >&2; exit 1
}
# Same Python minor as the repository .python-version pin; uv installs it when missing.
uv run --no-project --python 3.12 --managed-python python -I -B "$driver" "${args[@]}" ${flags[@]+"${flags[@]}"}
}

main "$@"
