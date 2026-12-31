# Reader for the resident hook handover proof written by
# extensions/agent-worktrees/resident-handover.mjs, sourced by the bash hook
# entries. Bash builtins only, so a yielding entry starts no process. Any doubt
# returns non-zero and the entry evaluates the event itself. Only Linux can prove
# the writer's process start; elsewhere the entry always evaluates.
#
# resident_handover_proven <pre|post> <leading event text>
resident_handover_proven() {
  local kind="$1" raw="$2" root path line flag stat rest
  local IFS=$' \t\n'
  local -a fields
  local event_re='^[{]"sessionId":"([A-Za-z0-9][A-Za-z0-9._-]{0,127})"'
  local proof_re='^[{]"schema":"agent-worktrees[.]resident-handover","version":1,"sessionId":"([^"]*)","pid":([1-9][0-9]{0,9}),"start":"([0-9]{1,20})","pre":(true|false),"post":(true|false)[}]$'
  [[ $raw =~ $event_re ]] || return 1
  local sid="${BASH_REMATCH[1]}"
  root="${COPILOT_HOME-}"
  root="${root#"${root%%[![:space:]]*}"}"
  root="${root%"${root##*[![:space:]]}"}"
  if [[ $root != /* ]]; then
    [ -n "${HOME:-}" ] || return 1
    root="$HOME/.copilot"
  fi
  path="$root/session-state/$sid/agent-worktrees-resident.json"
  [ -f "$path" ] && [ ! -L "$path" ] || return 1
  IFS= read -r -N 1025 line < "$path" || :
  [ "${#line}" -le 1024 ] && [[ $line =~ $proof_re ]] || return 1
  [ "${BASH_REMATCH[1]}" = "$sid" ] || return 1
  case "$kind" in
    pre) flag="${BASH_REMATCH[4]}" ;;
    post) flag="${BASH_REMATCH[5]}" ;;
    *) return 1 ;;
  esac
  [ "$flag" = true ] || return 1
  local pid="${BASH_REMATCH[2]}" start="${BASH_REMATCH[3]}"
  [ "$pid" -le 2147483647 ] 2>/dev/null || return 1
  [ -r "/proc/$pid/stat" ] || return 1
  IFS= read -r stat < "/proc/$pid/stat" || return 1
  rest="${stat##*) }"
  read -r -a fields <<< "$rest" || return 1
  case "${fields[0]-}" in Z|X|x) return 1 ;; esac
  [ "${fields[19]-}" = "$start" ]
}
