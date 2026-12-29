# shellcheck shell=sh
# Canonical agent-worktrees runtime resolver -- sourced by the POSIX hooks and
# binstubs. Sets AW_PY and the payload-invocation contract's AGENT_RT_PY to the
# runtime slot python resolved via the junction-free `current-version` marker
# (the single source of truth; #1106):
#
#   ~/.agent-worktrees/current-version  ->  versions/<ver>/{bin/python|Scripts/python.exe}
#
# Nothing resolves through the retired `.venv` link. Both variables are empty
# when no runtime slot is installed (callers degrade gracefully / no-op).
#
# Resolution order (#742): the marker is written atomically (temp + rename), so
# it is never observed half-written or transiently absent during a swap. When it
# IS absent, a call must not silently bind a *different* (possibly still-
# installing) slot -- so the fallback prefers the `last-known-good` version (the
# last version the installer activated) over a newest-slot guess, and only
# guesses the newest slot on a true first-run (no marker and no last-known-good).
# The hot path (a present, resolvable marker) is unchanged: last-known-good is
# read only when the marker fails.
#
# Application slots contain a physical .venv; historical direct-slot
# environments remain supported, including Windows slots under git-bash.
#
# AW_FENCED is empty unless a footprint migration's copy-window fence outlasted
# the bounded wait below; it then names that migration and AW_PY is empty on
# purpose. A caller that would treat an empty AW_PY as a missing install
# (self-provisioning, a PATH-python fallback) must exit 75 instead.
AW_PY=""
AW_FENCED=""
_aw_trace_buffer=""
_aw_norm_path() {
  _aw_np="$1"
  _aw_np_prefix=""
  case "$_aw_np" in
    ///*) ;;
    //*) _aw_np_prefix="//"; _aw_np="${_aw_np#//}" ;;
  esac
  while :; do
    case "$_aw_np" in
      *//*) _aw_np="${_aw_np%%//*}/${_aw_np#*//}" ;;
      *) break ;;
    esac
  done
  _aw_np="${_aw_np_prefix}${_aw_np}"
  while [ "$_aw_np" != "/" ] && [ "$_aw_np" != "//" ] && [ "${_aw_np%/}" != "$_aw_np" ]; do
    _aw_np="${_aw_np%/}"
  done
  printf '%s' "$_aw_np"
}
_aw_home="$(_aw_norm_path "${HOME:-}")"
_aw_explicit_root=0
_awr=""
if [ -n "${AGENT_RT_ROOT:-}" ]; then
  _aw_explicit_root=1
  _awr="$AGENT_RT_ROOT"
else
  if [ "${_aw_published_root:-}" = "app" ] && [ -n "$_aw_home" ]; then
    _awr="$_aw_home/.copilot-extensions/apps/agent-worktrees"
  else
    _aw_self_src=""
    if [ -n "${BASH_VERSION:-}" ]; then
      eval '_aw_self_src="${BASH_SOURCE[0]:-}"'
    elif [ -n "${ZSH_VERSION:-}" ]; then
      eval '_aw_self_src="${(%):-%N}"'
    fi
    if [ -n "$_aw_self_src" ] && [ -n "$_aw_home" ]; then
      case "$_aw_self_src" in
        */resolve-runtime.sh|resolve-runtime.sh)
          if [ "${_aw_self_src#*/}" != "$_aw_self_src" ]; then
            _aw_self_bin=$(cd -P -- "${_aw_self_src%/*}" 2>/dev/null && pwd) || _aw_self_bin=""
          else
            _aw_self_bin=$(pwd -P 2>/dev/null) || _aw_self_bin=""
          fi
          _aw_app_cand=$(cd -P -- "$_aw_home/.copilot-extensions/apps/agent-worktrees/bin" 2>/dev/null && pwd) || _aw_app_cand=""
          if [ -n "$_aw_self_bin" ] && [ "$_aw_self_bin" = "$_aw_app_cand" ]; then
            _awr="$_aw_home/.copilot-extensions/apps/agent-worktrees"
          fi
          ;;
      esac
    fi
    [ -n "$_awr" ] || _awr="${_aw_home:-$HOME}/.agent-worktrees" # footprint-path: allow legacy-fallback
  fi
fi

# footprint-follow: 1
# After `worktree-manager footprint migrate` switches footprints, live sessions
# keep sourcing this resolver with the outgoing root. Once the migration has
# published its follow record (suite footprint-migration/selected.json), the
# install-footprint selector alone picks the side: resolve the selected
# footprint's slot; its code reads and writes the selected state roots, so
# sessions need no restart. The record is published before the selector is
# committed, and the migration's fence holds callers (up to 60s) from before the
# copy until the selector is settled; if it is still up, nothing resolves
# (callers no-op) rather than write a side the copy already read.
# AGENT_RT_FOLLOW=0 opts out (the installer's slot probe).
_aw_fence_active() {
  _aw_fence_id=""
  [ -e "$_aw_fdir/fence" ] || [ -L "$_aw_fdir/fence" ] || return 0
  _aw_fence_id='?'
  if [ ! -f "$_aw_fdir/fence" ] || [ -L "$_aw_fdir/fence" ]; then return 0; fi
  _aw_fpid=""; _aw_fexp=""; _aw_fid=""; _aw_fextra=""
  _aw_bytes=$(LC_ALL=C od -An -v -tu1 -N4097 "$_aw_fdir/fence" 2>/dev/null) || return 0
  # Cache exact bytes, not timestamps: a same-size in-place change still gets parsed.
  if [ "$_aw_bytes" != "$_aw_fence_cached_bytes" ]; then
    _aw_fence_cached_bytes=$_aw_bytes
    _aw_fence_record=$(printf '%s\n' "$_aw_bytes" | LC_ALL=C awk '
      {
        for (i = 1; i <= NF; i++) {
          b = $i + 0
          if (++n > 4096 || (b != 9 && b != 10 && b != 13 && (b < 32 || b > 126))) { bad = 1; exit }
          text = text sprintf("%c", b)
        }
      }
      END {
        if (bad) exit 1
        n = split(text, lines, "\n")
        for (i = 1; i <= n; i++) {
          $0 = lines[i]
          gsub(/\r/, " ")
          if (NF) {
            if (seen++ || NF != 3) exit 1
            record = $1 " " $2 " " $3
          }
        }
        if (seen != 1) exit 1
        print record
      }
    ') || _aw_fence_record=""
  fi
  read -r _aw_fpid _aw_fexp _aw_fid _aw_fextra <<EOF
$_aw_fence_record
EOF
  case "$_aw_fpid" in ''|*[!0-9]*) return 0 ;; esac
  case "$_aw_fexp" in ''|*[!0-9]*) return 0 ;; esac
  if ! { [ "$_aw_fpid" -gt 0 ] && [ "$_aw_fpid" -le 2147483647 ] &&
         [ "$_aw_fexp" -le 9223372036854775807 ] && [ -n "$_aw_fid" ] && [ -z "$_aw_fextra" ]; } 2>/dev/null; then
    return 0
  fi
  _aw_fence_id=""
  [ "$(date +%s 2>/dev/null || echo 0)" -lt "$_aw_fexp" ] || return 0
  # The migration's own children (its lifecycle verbs) are never fenced.
  [ "${COPILOT_FOOTPRINT_FENCE_OWNER:-}" != "$_aw_fid" ] || return 0
  kill -0 "$_aw_fpid" 2>/dev/null || [ -d "/proc/$_aw_fpid" ] || return 0
  _aw_fence_id=$_aw_fid
}

_aw_follow_selector() {
  if [ ! -e "$_aw_suite/install-footprint" ] && [ ! -L "$_aw_suite/install-footprint" ]; then printf legacy; return 0; fi
  [ -f "$_aw_suite/install-footprint" ] && [ ! -L "$_aw_suite/install-footprint" ] || return 0
  _aw_fline=""
  _aw_fextra=""
  {
    IFS= read -r _aw_fline || [ -n "$_aw_fline" ] || return 0
    if IFS= read -r _aw_fextra || [ -n "$_aw_fextra" ]; then
      return 0
    fi
  } < "$_aw_suite/install-footprint" 2>/dev/null || return 0
  _aw_cr=$(printf '\r')
  case "$_aw_fline" in
    new|"new$_aw_cr") printf new ;;
    legacy|"legacy$_aw_cr") printf legacy ;;
  esac
}

# selected.json is written by footprint_follow.write_selected (indent=2).
_aw_follow_record() {
  grep -q '^  "schema": "copilot-extensions.footprint-follow",$' "$_aw_fdir/selected.json" \
    2>/dev/null
}

# This shell's start in the migration census's units (Linux /proc stat field
# 22), or '-' when unknown. Never `set --`: this file is sourced.
_aw_process_started() {
  _aw_ppid="${1:-$$}"
  _aw_pstat=""
  [ "$(uname -s 2>/dev/null)" = Linux ] && _aw_pstat=$(cat "/proc/$_aw_ppid/stat" 2>/dev/null)
  _aw_pstart=$(printf '%s' "${_aw_pstat##*) }" | cut -d ' ' -f 20 2>/dev/null)
  case "$_aw_pstart" in ''|*[!0-9]*) printf '%s' - ;; *) printf '%s' "$_aw_pstart" ;; esac
}

_aw_follow_blocked=0
if [ "${AGENT_RT_FOLLOW:-}" != 0 ] && [ -n "${_aw_home:-}" ]; then
  _aw_suite="$_aw_home/.copilot-extensions"
  _aw_fdir="$_aw_suite/footprint-migration"
  _aw_side=""
  _aw_r_norm="$(_aw_norm_path "$_awr")"
  case "$_aw_r_norm" in
    "$_aw_home/.agent-worktrees") _aw_side=legacy ;;
    "$_aw_suite/apps/agent-worktrees") _aw_side=new ;;
  esac
  if [ -n "$_aw_side" ] && [ -d "$_aw_fdir" ]; then
    _aw_fence_cached_bytes=""; _aw_fence_record=""
    _aw_fence_active
    if [ -n "$_aw_fence_id" ]; then
      # Registered so the migration's drain does not count this caller as a writer;
      # bound to the migration and this process incarnation, never a reused PID.
      _aw_sub_pid=""
      if [ -n "${BASH_VERSION:-}" ]; then
        eval '_aw_sub_pid="${BASHPID:-}"'
      fi
      { mkdir -p "$_aw_fdir/fence-waiters" &&
        printf '%s %s\n' "$_aw_fence_id" "$(_aw_process_started "$$")" > "$_aw_fdir/fence-waiters/$$" &&
        { [ -z "$_aw_sub_pid" ] || [ "$_aw_sub_pid" = "$$" ] ||
          printf '%s %s\n' "$_aw_fence_id" "$(_aw_process_started "$_aw_sub_pid")" > "$_aw_fdir/fence-waiters/$_aw_sub_pid"; }
      } 2>/dev/null || true
      # AGENT_RT_FENCE_WAIT may only shorten the 60s hold (diagnostics, tests).
      _aw_fence_wait=60
      case "${AGENT_RT_FENCE_WAIT:-}" in
        ''|*[!0-9]*) ;;
        *) [ "$AGENT_RT_FENCE_WAIT" -lt 60 ] 2>/dev/null && _aw_fence_wait=$AGENT_RT_FENCE_WAIT ;;
      esac
      _aw_fence_deadline=$(( $(date +%s 2>/dev/null || echo 0) + _aw_fence_wait ))
      while [ -n "$_aw_fence_id" ] &&
            [ "$(date +%s 2>/dev/null || echo 0)" -lt "$_aw_fence_deadline" ]; do
        sleep 0.25 2>/dev/null || sleep 1
        _aw_fence_active
      done
      rm -f "$_aw_fdir/fence-waiters/$$" 2>/dev/null || true
      [ -z "$_aw_sub_pid" ] || [ "$_aw_sub_pid" = "$$" ] || rm -f "$_aw_fdir/fence-waiters/$_aw_sub_pid" 2>/dev/null || true
      if [ -n "$_aw_fence_id" ]; then
        if [ "$_aw_fence_id" = '?' ]; then
          printf '%s\n' "footprint migration write fence is unreadable or invalid; inspect with 'worktree-manager footprint migrate --status'" >&2
        else
          printf '%s\n' "footprint migration $_aw_fence_id is copying state; retry shortly" >&2
        fi
        _aw_follow_blocked=1
        AW_FENCED="$_aw_fence_id"
      fi
    fi
    if [ "$_aw_follow_blocked" = 0 ] && { [ ! -x "$_aw_fdir" ] ||
         [ -e "$_aw_fdir/reconciliation-hold" ] || [ -L "$_aw_fdir/reconciliation-hold" ]; }; then
      printf '%s\n' "footprint migration reconciliation holds writers until the pending exchange is settled" >&2
      AW_FENCED='?'
      _aw_follow_blocked=1
    fi
    _aw_fsel=$(_aw_follow_selector)
    # A failed rollback that left the selector unreadable holds callers until it is repaired.
    if [ -z "$_aw_fsel" ] && [ "$_aw_follow_blocked" = 0 ] && [ -e "$_aw_fdir/recovery" ]; then
      _aw_rid=""
      { read -r _aw_rid; } < "$_aw_fdir/recovery" 2>/dev/null || true
      _aw_rid=$(printf '%s' "$_aw_rid" | tr -d ' \t\r')
      [ -n "$_aw_rid" ] || _aw_rid="?"
      printf '%s\n' "footprint migration $_aw_rid left the install-footprint selector unreadable; repair it before retrying" >&2
      _aw_follow_blocked=1
      AW_FENCED="$_aw_rid"
    fi
    if [ -n "$_aw_fsel" ] && _aw_follow_record; then
      if [ "$_aw_fsel" = new ] && [ "$_aw_side" = legacy ]; then
        _awr="$_aw_suite/apps/agent-worktrees"
      elif [ "$_aw_fsel" = legacy ] && [ "$_aw_side" = new ]; then
        _awr="$_aw_home/.agent-worktrees"
      fi
    elif [ "$_aw_follow_blocked" = 0 ] && [ "$_aw_explicit_root" = 0 ] &&
         [ "$_aw_side" = legacy ] && [ "$_aw_fsel" = new ]; then
      _awr="$_aw_suite/apps/agent-worktrees"
    fi
  elif [ "$_aw_explicit_root" = 0 ] && [ "$_aw_side" = legacy ]; then
    if [ "$(_aw_follow_selector)" = new ]; then
      _awr="$_aw_suite/apps/agent-worktrees"
    fi
  fi
fi
_awv=""
_aw_trace_source=""
_aw_trace_version=""
_aw_bt_plugin="${COPILOT_EXTENSIONS_BOOT_TRACE_PLUGIN:-${_awr##*/}}"
_aw_bt_plugin="${_aw_bt_plugin#.}"
_aw_bt_log_path="${COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH:-$_awr/logs/activity.jsonl}"

_aw_boot_trace_ms() {
  _aw_bt_raw=""
  if _aw_bt_raw="$(date +%s%3N 2>/dev/null)"; then
    case "$_aw_bt_raw" in
      [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9])
        printf '%s\n' "$_aw_bt_raw"
        return 0
        ;;
    esac
  fi
  if _aw_bt_raw="$(date +%s%N 2>/dev/null)"; then
    case "$_aw_bt_raw" in
      [0-9]*)
        if [ "${#_aw_bt_raw}" -eq 19 ]; then
          printf '%s\n' "${_aw_bt_raw%??????}"
          return 0
        fi
        ;;
    esac
  fi
  if _aw_bt_raw="$(date +%s 2>/dev/null)"; then
    case "$_aw_bt_raw" in
      [0-9]*) printf '%s000\n' "$_aw_bt_raw"; return 0 ;;
    esac
  fi
  printf '0000000000000\n'
}

_aw_boot_trace_iso() {
  if _aw_bt_iso="$(date -u +%Y-%m-%dT%H:%M:%S+00:00 2>/dev/null)"; then
    printf '%s\n' "$_aw_bt_iso"
    return 0
  fi
  printf '1970-01-01T00:00:00+00:00\n'
}

_aw_boot_trace_log() {
  [ "${AGENT_RT_RESOLVE_TRACE_MODE:-}" != read-only ] || return 0
  [ -n "${_aw_bt_log_path:-}" ] || return 0
  [ -d "$_awr" ] || return 0
  _aw_phase="$1"
  _aw_now_ms="$2"
  _aw_emitter="$3"
  _aw_resolution_source="${4-}"
  _aw_result="${5-}"
  _aw_version="${6-}"
  _aw_dispatch_path="${7-}"
  _aw_bt_log_dir="${_aw_bt_log_path%/*}"
  _aw_bt_line="{\"ts\":\"$(_aw_boot_trace_iso)\",\"event\":\"boot_trace\",\"plugin\":\"$_aw_bt_plugin\",\"phase\":\"$_aw_phase\",\"t_ms\":$_aw_now_ms,\"pid\":$$"
  if [ -n "${HOSTNAME:-}" ]; then
    _aw_bt_line="$_aw_bt_line,\"host\":\"$HOSTNAME\""
  fi
  _aw_bt_line="$_aw_bt_line,\"source\":\"$_aw_emitter\""
  if [ -n "$_aw_resolution_source" ]; then
    _aw_bt_line="$_aw_bt_line,\"resolution_source\":\"$_aw_resolution_source\""
  fi
  if [ -n "$_aw_result" ]; then
    _aw_bt_line="$_aw_bt_line,\"result\":\"$_aw_result\""
  fi
  if [ -n "$_aw_version" ]; then
    _aw_bt_line="$_aw_bt_line,\"version\":\"$_aw_version\""
  fi
  if [ -n "$_aw_dispatch_path" ]; then
    _aw_bt_line="$_aw_bt_line,\"path\":\"$_aw_dispatch_path\""
  fi
  _aw_bt_line="$_aw_bt_line}"
  if [ "${AGENT_RT_RESOLVE_TRACE_MODE:-}" = ready ]; then
    _aw_trace_buffer="$_aw_trace_buffer$_aw_bt_line
"
    return 0
  fi
  if [ ! -d "$_aw_bt_log_dir" ]; then
    mkdir -p "$_aw_bt_log_dir" 2>/dev/null || return 0
  fi
  { printf '%s\n' "$_aw_bt_line" >> "$_aw_bt_log_path"; } 2>/dev/null || true
}

_aw_boot_trace() {
  _aw_phase="$1"
  _aw_emitter="${2-}"
  _aw_resolution_source="${3-}"
  _aw_result="${4-}"
  _aw_version="${5-}"
  _aw_dispatch_path="${6-}"
  _aw_now_ms="$(_aw_boot_trace_ms)"
  [ -n "$_aw_emitter" ] || _aw_emitter="resolver"
  _aw_boot_trace_log \
    "$_aw_phase" "$_aw_now_ms" "$_aw_emitter" \
    "$_aw_resolution_source" "$_aw_result" "$_aw_version" "$_aw_dispatch_path"
  [ -n "${COPILOT_EXTENSIONS_BOOT_TRACE:-}" ] || return 0
  _aw_bt_extra=""
  if [ -n "$_aw_resolution_source" ]; then
    _aw_bt_extra="source=$_aw_resolution_source"
  fi
  if [ -n "$_aw_result" ]; then
    _aw_bt_extra="${_aw_bt_extra}${_aw_bt_extra:+ }result=$_aw_result"
  fi
  if [ -n "$_aw_version" ]; then
    _aw_bt_extra="${_aw_bt_extra}${_aw_bt_extra:+ }version=$_aw_version"
  fi
  if [ -n "$_aw_dispatch_path" ]; then
    _aw_bt_extra="${_aw_bt_extra}${_aw_bt_extra:+ }path=$_aw_dispatch_path"
  fi
  if [ -n "$_aw_bt_extra" ]; then
    printf '::boot-trace:: plugin=%s phase=%s t=%s %s\n' \
      "$_aw_bt_plugin" "$_aw_phase" "$_aw_now_ms" "$_aw_bt_extra" >&2
  else
    printf '::boot-trace:: plugin=%s phase=%s t=%s\n' \
      "$_aw_bt_plugin" "$_aw_phase" "$_aw_now_ms" >&2
  fi
}

_aw_marker_valid() {
  [ -n "$1" ] || return 1
  awk -v expected="$1" '
    NR != 1 { bad = 1 }
    NR == 1 {
      if ($0 !~ /^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (0|[1-9][0-9]*)(, "payload_hash": "[^"\\]+")?\}$/) {
        bad = 1; next
      }
      version = $0
      sub(/^\{"version": "/, "", version)
      sub(/".*$/, "", version)
    }
    END { exit !(NR == 1 && !bad && version == expected) }
  ' "$_awr/versions/$1/.install-complete.json" 2>/dev/null
}

# -- helper: set AW_PY from a complete version's slot python --
_aw_try_slot() {
  [ -n "$1" ] || return 1
  _aw_marker_valid "$1" || return 1
  [ ! -L "$_awr/versions/$1/.venv" ] || return 1
  for _aw_environment in "$_awr/versions/$1/.venv" "$_awr/versions/$1"; do
    for _sub in bin/python Scripts/python.exe; do
      if [ -x "$_aw_environment/$_sub" ]; then AW_PY="$_aw_environment/$_sub"; return 0; fi
    done
  done
  return 1
}

_aw_version_key() {
  awk '
    {
      original = $0
      package = original
      if (match(package, /[+.]repair\.[0-9a-f]+$/) && RLENGTH == 40)
        package = substr(package, 1, RSTART - 1)
      if (package ~ /^[0-9]+\.[0-9]+\.[0-9]+([.-]dev[0-9]+)?(\+[a-z0-9][a-z0-9.-]*)?$/) {
        sub(/\+.*/, "", package)
        count = split(package, part, /[.-]/)
        phase = (count == 4) ? 0 : 1
        dev = (count == 4) ? part[4] : "dev0"
        sub(/^dev/, "", dev)
        printf "0:%020d.%020d.%020d.%d.%020d:%s\t%s\n", \
          part[1] + 0, part[2] + 0, part[3] + 0, phase, dev + 0, original, original
        next
      }
      key = ""; rest = $0
      while (match(rest, /[0-9]+/)) {
        key = key substr(rest, 1, RSTART - 1)
        number = substr(rest, RSTART, RLENGTH)
        key = key sprintf("%020d", number + 0)
        rest = substr(rest, RSTART + RLENGTH)
      }
      print "1:" key rest "\t" original
    }
  '
}

# Tier 1: the `current-version` marker (source of truth; atomically written).
_aw_boot_trace resolver-marker-start resolver current-version
[ "$_aw_follow_blocked" = 0 ] && [ -f "$_awr/current-version" ] && _awv=$(tr -d ' \t\r\n' < "$_awr/current-version" 2>/dev/null)
if [ -n "$_awv" ]; then _aw_try_slot "$_awv" || true; fi
if [ -n "$AW_PY" ]; then
  _aw_trace_source="current-version"
  _aw_trace_version="$_awv"
  _aw_boot_trace resolver-marker-result resolver current-version hit "$_awv"
else
  _aw_boot_trace resolver-marker-result resolver current-version miss
fi

# Tier 2: marker absent/stale -> the last version the installer activated
# (`last-known-good`), preferred over a newest-slot guess. Read only here, so the
# common tier-1 path pays nothing.
if [ -z "$AW_PY" ] && [ "$_aw_follow_blocked" = 0 ] && [ -f "$_awr/last-known-good" ]; then
  _aw_boot_trace resolver-marker-start resolver last-known-good
  _awlkg=$(tr -d ' \t\r\n' < "$_awr/last-known-good" 2>/dev/null)
  _aw_try_slot "$_awlkg" || true
  if [ -n "$AW_PY" ]; then
    _aw_trace_source="last-known-good"
    _aw_trace_version="$_awlkg"
    _aw_boot_trace resolver-marker-result resolver last-known-good hit "$_awlkg"
  else
    _aw_boot_trace resolver-marker-result resolver last-known-good miss
  fi
fi

# Tier 3: true first-run -> newest complete installed slot.
if [ -z "$AW_PY" ] && [ "$_aw_follow_blocked" = 0 ]; then
  _aw_source_present=0
  _aw_qualified_kind=source
  for _slot in "$_awr"/versions/*; do
    [ -d "$_slot" ] || continue
    case "${_slot##*/}" in
      *+source.*|*.source.*) _aw_source_present=1; break ;;
    esac
    if printf '%s\n' "${_slot##*/}" | grep -Eq '\.profile\.[0-9a-f]{16}([.+]repair\.[0-9a-f]{32})?$'; then
      _aw_source_present=1; _aw_qualified_kind=profile
    fi
  done
  if [ "$_aw_source_present" = 1 ]; then
    printf '%s\n' "Qualified runtime recovery requires an exact current-version or last-known-good selector; refusing unordered $_aw_qualified_kind fallback" >&2
  else
    for _awv in $(
      for _slot in "$_awr"/versions/*; do
        [ -d "$_slot" ] || continue
        printf '%s\n' "${_slot##*/}"
      done | _aw_version_key | LC_ALL=C sort | cut -f2-
    ); do
      if _aw_try_slot "$_awv"; then
        _aw_trace_source="newest"
        _aw_trace_version="$_awv"
      fi
    done
  fi
fi
if [ -n "$AW_PY" ]; then
  _aw_boot_trace resolver-slot-result resolver "$_aw_trace_source" resolved "$_aw_trace_version"
else
  _aw_boot_trace resolver-slot-result resolver none miss
fi
AGENT_RT_PY="$AW_PY"
if [ "${AGENT_RT_RESOLVE_TRACE_MODE:-}" = ready ] &&
   [ -n "$AW_PY" ] && [ -n "$_aw_trace_buffer" ]; then
  if mkdir -p "$_aw_bt_log_dir" 2>/dev/null; then
    { printf '%s' "$_aw_trace_buffer" >> "$_aw_bt_log_path"; } 2>/dev/null || true
  fi
fi
unset _awr _awv _awlkg _sub _slot _aw_environment _aw_source_present _aw_qualified_kind _aw_trace_source _aw_trace_version \
  _aw_trace_buffer _aw_follow_blocked _aw_home _aw_suite _aw_fdir _aw_side _aw_fence_id \
  _aw_bytes _aw_fence_cached_bytes _aw_fence_record \
  _aw_fence_wait _aw_fence_deadline _aw_fsel _aw_rid _aw_cr _aw_pstat _aw_pstart _aw_fpid _aw_fexp _aw_fid _aw_fextra \
  _aw_self_src _aw_self_bin _aw_app_cand _aw_published_root _aw_np _aw_np_prefix _aw_r_norm _aw_ppid _aw_sub_pid \
  _aw_bt_raw _aw_bt_plugin _aw_bt_extra _aw_bt_log_path _aw_bt_log_dir \
  _aw_bt_line _aw_bt_iso _aw_phase _aw_now_ms _aw_emitter \
  _aw_resolution_source _aw_result _aw_version _aw_dispatch_path \
  2>/dev/null || true
unset -f _aw_marker_valid _aw_try_slot _aw_version_key \
  _aw_fence_active _aw_follow_selector _aw_follow_record _aw_process_started _aw_norm_path \
  _aw_boot_trace_ms _aw_boot_trace_iso _aw_boot_trace_log _aw_boot_trace \
  2>/dev/null || true
