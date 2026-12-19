"""Remote Bash probe scripts and structured response parsing for transcript mirroring.

Provides:

* :func:`remote_script` (S4a): standalone ``O(N + K)`` Bash associative lookup
  eliminating the historical per-directory ``printf | tr | awk`` and ``find``
  subprocesses while keeping backward compatibility with direct callers.
* :func:`indexed_remote_script` (S4b): bounded catalog-driven probe script that
  stats only ``.`` plus active/backlogged targets on ordinary polls (zero
  directory enumeration), checks continuity anchors against truncation or
  same-size/larger replacement, supports producer catalog signals, and runs
  resumable paged compatibility discovery of at most ``B`` entries when due.
* :func:`parse_indexed_output` and :func:`parse_output`: structured parsers
  enforcing strict field/base64 validation and explicit completion markers.
"""

from __future__ import annotations

import base64
import re
import shlex
from dataclasses import dataclass, field

from .transcript_index import (
    FileIncarnation,
    ProbePlan,
    is_valid_safe_rel_file,
    is_valid_sid,
)

#: New transcripts written within this many minutes are mirrored (a running
#: session's is); one already mirrored keeps catching up regardless.
ACTIVE_MINUTES = 30
#: Bytes pulled per transcript per probe; a longer backlog catches up over later probes.
CHUNK_BYTES = 4 * 1024 * 1024
#: A chunk with no whole line doubles that transcript's read, up to this.
MAX_CHUNK_BYTES = 64 * 1024 * 1024

_SID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
_HEAD = "===ACS_T "
_WORKSPACE = "===ACS_W "
_META = "===ACS_M "
_UNCHANGED = "===ACS_U "
_MISSING = "===ACS_X "
_INDEX_ENTRY = "===ACS_I "
_PAGE = "===ACS_P "
_ROOT_SIG = "===ACS_S "
_PROD_SIG = "===ACS_C "
_DONE = "===ACS_T_DONE"

Chunk = tuple[str, int, int, bool, bytes]


@dataclass(frozen=True)
class DiscoveredSession:
    """One remote session observed during a bounded discovery page or producer catalog read."""

    sid: str
    incarnation: FileIncarnation
    mtime_epoch: int


@dataclass(frozen=True)
class DiscoveryPageProgress:
    """Resumable cursor position emitted at the end of a compatibility discovery page."""

    next_after_sid: str
    total: int
    wrapped: bool
    inspected: int


@dataclass
class IndexedRemoteOutput:
    """Structured parse result for an S4b indexed probe response."""

    chunks: list[Chunk] = field(default_factory=list)
    workspaces: dict[str, bytes] = field(default_factory=dict)
    metadata: dict[str, FileIncarnation] = field(default_factory=dict)
    unchanged_updates: dict[str, FileIncarnation] = field(default_factory=dict)
    missing_sids: set[str] = field(default_factory=set)
    discovered: list[DiscoveredSession] = field(default_factory=list)
    page_progress: DiscoveryPageProgress | None = None
    root_sig: str = ""
    producer_sig: str = ""
    complete: bool = False
    malformed_count: int = 0


def _clamp_int(value: int, *, low: int, high: int) -> int:
    ival = int(value)
    if ival < low:
        return low
    if ival > high:
        return high
    return ival


def remote_script(
    offsets: dict[str, int], *, limits: dict[str, int] | None = None,
    active_minutes: int = ACTIVE_MINUTES, chunk: int = CHUNK_BYTES,
) -> str:
    """Standalone Bash script using an O(N + K) associative lookup (S4a).

    Prints, for each transcript to mirror, ``<head> sid off size reset`` then
    the base64 of its bytes from ``off`` (and its ``workspace.yaml`` on first
    sight). A transcript already present in ``offsets`` or ``limits`` is read
    up to its limit regardless of age; an unknown one only when modified within
    ``active_minutes``.

    Prefer :func:`indexed_remote_script` (used by :class:`TranscriptMirror`)
    for bounded steady-state mirroring without full-history enumeration.
    """
    limits = limits or {}
    safe_chunk = _clamp_int(chunk, low=1, high=MAX_CHUNK_BYTES)
    safe_active_sec = _clamp_int(active_minutes, low=0, high=365 * 24 * 60) * 60
    known = " ".join(
        f"{sid}:{max(0, int(offsets.get(sid, 0)))}:"
        f"{_clamp_int(limits.get(sid, safe_chunk), low=1, high=MAX_CHUNK_BYTES)}"
        for sid in sorted(set(offsets) | set(limits)) if _SID.match(sid)
    )
    return "\n".join([
        f"cd ~/.copilot/session-state 2>/dev/null || {{ echo {shlex.quote(_DONE)}; exit 0; }}",
        "shopt -s nullglob",
        "now=${EPOCHSECONDS:-$(date +%s)}",
        f"known={shlex.quote(known)}",
        "declare -A known_off known_lim st_size st_ysec",
        "for ent in $known; do",
        "  sid=${ent%%:*}; rest=${ent#*:}; off=${rest%%:*}; lim=${rest#*:}",
        "  known_off[\"$sid\"]=$off; known_lim[\"$sid\"]=$lim",
        "done",
        "paths=()",
        "sids=()",
        "for name in *; do",
        "  [[ \"$name\" =~ ^[A-Za-z0-9][A-Za-z0-9-]{7,63}$ ]] || continue",
        "  sids+=(\"$name\"); paths+=(\"$name/events.jsonl\")",
        "done",
        "if (( ${#paths[@]} > 0 )); then",
        "  st_out=$(stat -c '%s|%Y|%n' -- \"${paths[@]}\" 2>/dev/null || true)",
        "  while IFS='|' read -r sz ys fn; do",
        "    [ -n \"$fn\" ] || continue",
        "    st_size[\"$fn\"]=$sz; st_ysec[\"$fn\"]=$ys",
        "  done <<< \"$st_out\"",
        "fi",
        "read_err=0",
        "for sid in \"${sids[@]}\"; do",
        "  f=\"$sid/events.jsonl\"",
        "  [ -n \"${st_size[$f]+x}\" ] || continue",
        "  size=${st_size[$f]}; ysec=${st_ysec[$f]}",
        "  if [ -n \"${known_off[$sid]+x}\" ]; then",
        "    off=${known_off[$sid]}; lim=${known_lim[$sid]}",
        "  else",
        f"    off=0; lim={safe_chunk}",
        f"    (( now - ysec < {safe_active_sec} )) || continue",
        "  fi",
        "  reset=0",
        "  if (( size < off )); then off=0; reset=1; fi",
        "  if (( reset == 0 && size <= off )); then continue; fi",
        "  payload=\"\"",
        "  if (( size > off )); then",
        "    rem=$((size - off)); rd=$((lim < rem ? lim : rem))",
        "    payload=$(tail -c +$((off + 1)) \"$f\" | head -c \"$rd\" | base64 -w0; "
        "ps=( \"${PIPESTATUS[@]}\" ); "
        "( (( ps[0] == 0 || ps[0] == 141 )) && (( ps[1] == 0 && ps[2] == 0 )) )) || { read_err=1; continue; }",
        "    [ -n \"$payload\" ] || { read_err=1; continue; }",
        "  fi",
        f"  printf '%s%s %s %s %s\\n%s\\n' {shlex.quote(_HEAD)} \"$sid\" \"$off\" \"$size\" \"$reset\" \"$payload\"",
        "  if (( off == 0 )) && [ -f \"$sid/workspace.yaml\" ]; then",
        "    wsp=$(base64 -w0 \"$sid/workspace.yaml\") || { read_err=1; continue; }",
        f"    printf '%s%s\\n%s\\n' {shlex.quote(_WORKSPACE)} \"$sid\" \"$wsp\"",
        "  fi",
        "done",
        f"(( read_err == 0 )) && echo {shlex.quote(_DONE)} || exit 1",
    ])


def indexed_remote_script(
    plan: ProbePlan,
    *,
    active_minutes: int = ACTIVE_MINUTES,
    chunk: int = CHUNK_BYTES,
    producer_catalog_rel: str | None = None,
) -> str:
    """Bounded S4b Bash probe script.

    On an ordinary no-discovery-due poll with unchanged root directory signature,
    executes a single ``stat`` over ``.`` plus the selected active/backlogged
    targets only -- zero directory enumeration, zero ``find``, zero ``awk``/``tr``.
    When a discovery page is due (or the root directory signature changed),
    inspects at most ``plan.discovery_page_size`` entries in one batched ``stat``
    using pure-Bash binary search over ``readdir`` names.
    """
    safe_chunk = _clamp_int(chunk, low=1, high=MAX_CHUNK_BYTES)
    safe_active_sec = _clamp_int(active_minutes, low=0, high=365 * 24 * 60) * 60
    safe_page_size = _clamp_int(plan.discovery_page_size, low=1, high=2000)
    safe_after = plan.discovery_after_sid if _SID.match(plan.discovery_after_sid) else ""
    safe_prod = (
        producer_catalog_rel
        if producer_catalog_rel is not None and is_valid_safe_rel_file(producer_catalog_rel)
        else ""
    )

    target_rows: list[str] = []
    for t in plan.targets:
        if not is_valid_sid(t.sid):
            continue
        fields = [
            t.sid,
            str(max(0, int(t.read_offset))),
            str(_clamp_int(t.limit, low=1, high=MAX_CHUNK_BYTES)),
            "1" if t.mirrored else "0",
            "" if t.dev is None else str(int(t.dev)),
            "" if t.ino is None else str(int(t.ino)),
            "" if t.size is None else str(max(0, int(t.size))),
            t.mtime,
            t.ctime,
            str(max(0, int(t.anchor_offset))),
            str(max(0, int(t.anchor_len))),
            t.anchor_b64,
            str(max(0, int(t.head_len))),
            t.head_b64,
            "1" if t.workspace_needed else "0",
        ]
        if any(("|" in f or "\n" in f or "\r" in f or "\x00" in f) for f in fields):
            continue
        target_rows.append("|".join(fields))

    targets_blob = "\n".join(target_rows)
    lines = [
        "cd ~/.copilot/session-state 2>/dev/null || exit 1",
        "shopt -s nullglob",
        "now=${EPOCHSECONDS:-$(date +%s)}",
        f"exp_root={shlex.quote(plan.expected_root_sig)}",
        f"prod_rel={shlex.quote(safe_prod)}",
        f"exp_prod={shlex.quote(plan.expected_producer_sig)}",
        f"do_discover={1 if plan.discover_page else 0}",
        f"cold_init={1 if plan.cold_init else 0}",
        f"after_sid={shlex.quote(safe_after)}",
        f"page_size={safe_page_size}",
        f"active_sec={safe_active_sec}",
        f"def_chunk={safe_chunk}",
        f"targets_blob={shlex.quote(targets_blob)}",
        "declare -a t_sid t_off t_lim t_mir t_dev t_ino t_size t_mt t_ct t_aoff t_alen t_ab64 t_hlen t_hb64 t_ws",
        "declare -A seen_path target_set st_dev st_ino st_size st_ysec st_mt st_ct",
        "stat_paths=( \".\" )",
        "seen_path[\".\"]=1",
        "if [ -n \"$prod_rel\" ]; then stat_paths+=(\"$prod_rel\"); seen_path[\"$prod_rel\"]=1; fi",
        "if [ -n \"$targets_blob\" ]; then",
        "  while IFS='|' read -r s off lim mir dv ino sz mt ct aoff alen ab64 hlen hb64 ws; do",
        "    [ -n \"$s\" ] || continue",
        "    t_sid+=(\"$s\"); t_off+=(\"$off\"); t_lim+=(\"$lim\"); t_mir+=(\"$mir\")",
        "    t_dev+=(\"$dv\"); t_ino+=(\"$ino\"); t_size+=(\"$sz\"); t_mt+=(\"$mt\"); t_ct+=(\"$ct\")",
        "    t_aoff+=(\"$aoff\"); t_alen+=(\"$alen\"); t_ab64+=(\"$ab64\")",
        "    t_hlen+=(\"$hlen\"); t_hb64+=(\"$hb64\"); t_ws+=(\"$ws\")",
        "    target_set[\"$s\"]=1",
        "    p=\"$s/events.jsonl\"",
        "    if [ -z \"${seen_path[$p]+x}\" ]; then stat_paths+=(\"$p\"); seen_path[\"$p\"]=1; fi",
        "  done <<< \"$targets_blob\"",
        "fi",
        "_acs_stat_batch() {",
        "  (( $# > 0 )) || return 0",
        "  local out dv ino sz ys mt ct fn",
        "  out=$(stat -c '%d|%i|%s|%Y|%y|%z|%n' -- \"$@\" 2>/dev/null || true)",
        "  while IFS='|' read -r dv ino sz ys mt ct fn; do",
        "    [ -n \"$fn\" ] || continue",
        "    st_dev[\"$fn\"]=$dv; st_ino[\"$fn\"]=$ino; st_size[\"$fn\"]=$sz",
        "    st_ysec[\"$fn\"]=$ys; st_mt[\"$fn\"]=$mt; st_ct[\"$fn\"]=$ct",
        "  done <<< \"$out\"",
        "}",
        "read_err=0",
        "_acs_emit_chunk() {",
        "  local sid=$1 f=$2 off=$3 lim=$4 rst=$5 dv=$6 ino=$7 sz=$8 mt=$9 ct=${10} ws=${11} payload=\"\" wsp=\"\" rem rd",
        "  if (( sz > off )); then",
        "    rem=$((sz - off)); rd=$((lim < rem ? lim : rem))",
        "    payload=$(tail -c +$((off + 1)) \"$f\" | head -c \"$rd\" | base64 -w0; "
        "ps=( \"${PIPESTATUS[@]}\" ); "
        "( (( ps[0] == 0 || ps[0] == 141 )) && (( ps[1] == 0 && ps[2] == 0 )) )) || { read_err=1; return 1; }",
        "    [ -n \"$payload\" ] || { read_err=1; return 1; }",
        "  fi",
        f"  printf '%s%s %s %s %s %s|%s\\n' {shlex.quote(_META)} \"$sid\" \"$dv\" \"$ino\" \"$sz\" \"$mt\" \"$ct\"",
        f"  printf '%s%s %s %s %s\\n%s\\n' {shlex.quote(_HEAD)} \"$sid\" \"$off\" \"$sz\" \"$rst\" \"$payload\"",
        "  if (( off == 0 || ws == 1 )) && [ -f \"$sid/workspace.yaml\" ]; then",
        "    wsp=$(base64 -w0 \"$sid/workspace.yaml\") || { read_err=1; return 1; }",
        f"    printf '%s%s\\n%s\\n' {shlex.quote(_WORKSPACE)} \"$sid\" \"$wsp\"",
        "  fi",
        "}",
        "_acs_stat_batch \"${stat_paths[@]}\"",
        "root_sig=\"${st_dev[.]}|${st_ino[.]}|${st_mt[.]}|${st_ct[.]}\"",
        f"printf '%s%s\\n' {shlex.quote(_ROOT_SIG)} \"$root_sig\"",
        "root_changed=0",
        "if [ -n \"$exp_root\" ] && [ \"$root_sig\" != \"$exp_root\" ]; then",
        "  root_changed=1; do_discover=1",
        "fi",
        "for (( i = 0; i < ${#t_sid[@]}; i++ )); do",
        "  sid=${t_sid[$i]}; f=\"$sid/events.jsonl\"",
        "  if [ -z \"${st_size[$f]+x}\" ]; then",
        f"    printf '%s%s\\n' {shlex.quote(_MISSING)} \"$sid\"; continue",
        "  fi",
        "  cdv=${st_dev[$f]}; cin=${st_ino[$f]}; csz=${st_size[$f]}; cmt=${st_mt[$f]}; cct=${st_ct[$f]}",
        "  off=${t_off[$i]}; lim=${t_lim[$i]}; mir=${t_mir[$i]}",
        "  edv=${t_dev[$i]}; ein=${t_ino[$i]}; esz=${t_size[$i]}; emt=${t_mt[$i]}; ect=${t_ct[$i]}",
        "  if (( mir == 0 )); then",
        "    if [ -n \"$edv\" ] && [ \"$cdv\" = \"$edv\" ] && [ \"$cin\" = \"$ein\" ] && [ \"$csz\" = \"$esz\" ] && [ \"$cmt\" = \"$emt\" ] && [ \"$cct\" = \"$ect\" ]; then",
        "      continue",
        "    fi",
        "    if (( csz > 0 )); then",
        "      _acs_emit_chunk \"$sid\" \"$f\" 0 \"$lim\" 0 \"$cdv\" \"$cin\" \"$csz\" \"$cmt\" \"$cct\" 1",
        "    else",
        f"      printf '%s%s %s %s %s %s|%s\\n' {shlex.quote(_UNCHANGED)} \"$sid\" \"$cdv\" \"$cin\" \"$csz\" \"$cmt\" \"$cct\"",
        "    fi",
        "    continue",
        "  fi",
        "  if [ -n \"$edv\" ] && [ \"$cdv\" = \"$edv\" ] && [ \"$cin\" = \"$ein\" ] && [ \"$csz\" = \"$off\" ] && [ \"$cmt\" = \"$emt\" ] && [ \"$cct\" = \"$ect\" ]; then",
        "    continue",
        "  fi",
        "  rst=0",
        "  if [ -n \"$edv\" ] && { [ \"$cdv\" != \"$edv\" ] || [ \"$cin\" != \"$ein\" ]; }; then",
        "    off=0; rst=1",
        "  elif (( csz < off )); then",
        "    off=0; rst=1",
        "  elif (( csz == off )) && (( off > 0 )); then",
        "    # Size equals read_offset without a confirmed unchanged incarnation (either",
        "    # timestamps mutated on known incarnation, or incarnation unknown after recovery):",
        "    # reset rather than trusting sparse anchors against middle-only overwrites.",
        "    off=0; rst=1",
        "  elif [ -n \"$edv\" ] && [ -n \"$esz\" ] && (( csz == esz )) && { [ \"$cmt\" != \"$emt\" ] || [ \"$cct\" != \"$ect\" ]; }; then",
        "    # Backlogged transcript whose remote size stayed equal while timestamps mutated:",
        "    # reset rather than appending new bytes onto a potentially replaced prefix.",
        "    off=0; rst=1",
        "  elif (( off > 0 )); then",
        "    aoff=${t_aoff[$i]}; alen=${t_alen[$i]}; ab64=${t_ab64[$i]}",
        "    hlen=${t_hlen[$i]}; hb64=${t_hb64[$i]}",
        "    if [ -z \"$ab64\" ] || (( alen <= 0 )); then",
        "      off=0; rst=1",
        "    else",
        "      got_a=$(tail -c +$((aoff + 1)) \"$f\" | head -c \"$alen\" | base64 -w0; "
        "ps=( \"${PIPESTATUS[@]}\" ); "
        "( (( ps[0] == 0 || ps[0] == 141 )) && (( ps[1] == 0 && ps[2] == 0 )) )) || { read_err=1; continue; }",
        "      if [ \"$got_a\" != \"$ab64\" ]; then",
        "        off=0; rst=1",
        "      elif [ -n \"$hb64\" ] && (( hlen > 0 )); then",
        "        got_h=$(head -c \"$hlen\" \"$f\" | base64 -w0; "
        "ps=( \"${PIPESTATUS[@]}\" ); "
        "( (( ps[0] == 0 || ps[0] == 141 )) && (( ps[1] == 0 )) )) || { read_err=1; continue; }",
        "        if [ \"$got_h\" != \"$hb64\" ]; then off=0; rst=1; fi",
        "      fi",
        "      if (( rst == 0 && csz == off )); then",
        f"        printf '%s%s %s %s %s %s|%s\\n' {shlex.quote(_UNCHANGED)} \"$sid\" \"$cdv\" \"$cin\" \"$csz\" \"$cmt\" \"$cct\"",
        "        continue",
        "      fi",
        "    fi",
        "  elif (( csz == 0 )); then",
        f"    printf '%s%s %s %s %s %s|%s\\n' {shlex.quote(_UNCHANGED)} \"$sid\" \"$cdv\" \"$cin\" \"$csz\" \"$cmt\" \"$cct\"",
        "    continue",
        "  fi",
        "  _acs_emit_chunk \"$sid\" \"$f\" \"$off\" \"$lim\" \"$rst\" \"$cdv\" \"$cin\" \"$csz\" \"$cmt\" \"$cct\" \"${t_ws[$i]}\"",
        "done",
        "used_prod=0",
        "if [ -n \"$prod_rel\" ] && [ -n \"${st_size[$prod_rel]+x}\" ]; then",
        "  prod_sig=\"${st_dev[$prod_rel]}|${st_ino[$prod_rel]}|${st_size[$prod_rel]}|${st_mt[$prod_rel]}|${st_ct[$prod_rel]}\"",
        "  if [ \"$prod_sig\" = \"$exp_prod\" ]; then",
        f"    printf '%s%s\\n' {shlex.quote(_PROD_SIG)} \"$prod_sig\"",
        "    used_prod=1",
        "  else",
        "    prod_sids=(); prod_paths=(); prod_trunc=0",
        "    if [ -r \"$prod_rel\" ]; then",
        "      while IFS= read -r cand || [ -n \"$cand\" ]; do",
        "        cand=${cand%$'\\r'}",
        "        [[ \"$cand\" =~ ^[A-Za-z0-9][A-Za-z0-9-]{7,63}$ ]] || continue",
        "        if (( ${#prod_sids[@]} >= page_size )); then prod_trunc=1; break; fi",
        "        prod_sids+=(\"$cand\")",
        "        p=\"$cand/events.jsonl\"",
        "        if [ -z \"${seen_path[$p]+x}\" ]; then prod_paths+=(\"$p\"); seen_path[\"$p\"]=1; fi",
        "      done < \"$prod_rel\" || prod_trunc=1",
        "    else",
        "      prod_trunc=1",
        "    fi",
        "    _acs_stat_batch \"${prod_paths[@]}\"",
        "    for cand in \"${prod_sids[@]}\"; do",
        "      p=\"$cand/events.jsonl\"",
        "      if [ -z \"${st_size[$p]+x}\" ]; then prod_trunc=1; continue; fi",
        f"      printf '%s%s %s %s %s %s %s|%s\\n' {shlex.quote(_INDEX_ENTRY)} \"$cand\" \"${{st_dev[$p]}}\" \"${{st_ino[$p]}}\" \"${{st_size[$p]}}\" \"${{st_ysec[$p]}}\" \"${{st_mt[$p]}}\" \"${{st_ct[$p]}}\"",
        "      if (( cold_init == 1 )) && [ -z \"${target_set[$cand]+x}\" ] && (( now - st_ysec[$p] < active_sec )) && (( st_size[$p] > 0 )); then",
        "        _acs_emit_chunk \"$cand\" \"$p\" 0 \"$def_chunk\" 0 \"${st_dev[$p]}\" \"${st_ino[$p]}\" \"${st_size[$p]}\" \"${st_mt[$p]}\" \"${st_ct[$p]}\" 1",
        "      fi",
        "    done",
        "    if (( prod_trunc == 0 )); then",
        f"      printf '%s%s\\n' {shlex.quote(_PROD_SIG)} \"$prod_sig\"",
        "      used_prod=1",
        "    else",
        "      do_discover=1",
        "    fi",
        "  fi",
        "fi",
        "if (( do_discover == 1 && used_prod == 0 )); then",
        "  entries=( * )",
        "  total=${#entries[@]}",
        "  start=0",
        "  if [ -n \"$after_sid\" ] && (( total > 0 )); then",
        "    lo=0; hi=$total",
        "    while (( lo < hi )); do",
        "      mid=$(( (lo + hi) / 2 ))",
        "      if [[ \"${entries[$mid]}\" > \"$after_sid\" ]]; then hi=$mid; else lo=$((mid + 1)); fi",
        "    done",
        "    start=$lo",
        "  fi",
        "  page_sids=(); page_paths=(); idx=$start; scanned=0; last_name=\"\"",
        "  while (( idx < total && scanned < page_size )); do",
        "    cand=${entries[$idx]}; idx=$((idx + 1)); last_name=$cand",
        "    if [[ \"$cand\" =~ ^[A-Za-z0-9][A-Za-z0-9-]{7,63}$ ]]; then",
        "      page_sids+=(\"$cand\"); scanned=$((scanned + 1))",
        "      p=\"$cand/events.jsonl\"",
        "      if [ -z \"${seen_path[$p]+x}\" ]; then page_paths+=(\"$p\"); seen_path[\"$p\"]=1; fi",
        "    fi",
        "  done",
        "  if (( idx >= total )); then wrapped=1; next_after=\"-\"; else wrapped=0; next_after=$last_name; fi",
        "  _acs_stat_batch \"${page_paths[@]}\"",
        "  for cand in \"${page_sids[@]}\"; do",
        "    p=\"$cand/events.jsonl\"",
        "    [ -n \"${st_size[$p]+x}\" ] || continue",
        f"    printf '%s%s %s %s %s %s %s|%s\\n' {shlex.quote(_INDEX_ENTRY)} \"$cand\" \"${{st_dev[$p]}}\" \"${{st_ino[$p]}}\" \"${{st_size[$p]}}\" \"${{st_ysec[$p]}}\" \"${{st_mt[$p]}}\" \"${{st_ct[$p]}}\"",
        "    if (( cold_init == 1 )) && [ -z \"${target_set[$cand]+x}\" ] && (( now - st_ysec[$p] < active_sec )) && (( st_size[$p] > 0 )); then",
        "      _acs_emit_chunk \"$cand\" \"$p\" 0 \"$def_chunk\" 0 \"${st_dev[$p]}\" \"${st_ino[$p]}\" \"${st_size[$p]}\" \"${st_mt[$p]}\" \"${st_ct[$p]}\" 1",
        "    fi",
        "  done",
        f"  printf '%s%s %s %s %s\\n' {shlex.quote(_PAGE)} \"$next_after\" \"$total\" \"$wrapped\" \"${{#page_sids[@]}}\"",
        "fi",
        f"(( read_err == 0 )) && echo {shlex.quote(_DONE)} || exit 1",
    ]
    return "\n".join(lines)


def _parse_incarnation_fields(rest: str) -> tuple[str, FileIncarnation] | None:
    """Parse ``<sid> <dev> <ino> <size> <mtime>|<ctime>``."""
    parts = rest.split(" ", 4)
    if len(parts) != 5 or not _SID.match(parts[0]):
        return None
    mt_ct = parts[4].split("|", 1)
    if len(mt_ct) != 2:
        return None
    try:
        dev, ino, size = int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError:
        return None
    if size < 0:
        return None
    return parts[0], FileIncarnation(dev=dev, ino=ino, size=size, mtime=mt_ct[0], ctime=mt_ct[1])


def parse_indexed_output(text: str) -> IndexedRemoteOutput:
    """Parse an S4b indexed probe response (backward-compatible with plain ``remote_script`` output)."""
    out = IndexedRemoteOutput()
    lines = (text or "").splitlines()
    out.complete = _DONE in (ln.strip() for ln in lines)
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line == _DONE:
            continue
        if line.startswith(_HEAD):
            parts = line[len(_HEAD):].split()
            payload = lines[i].strip() if i < len(lines) else ""
            i += 1
            if len(parts) != 4 or not _SID.match(parts[0]) or parts[3] not in ("0", "1"):
                out.malformed_count += 1
                continue
            try:
                off, size, reset = int(parts[1]), int(parts[2]), parts[3] == "1"
                if off < 0 or size < 0:
                    raise ValueError("negative offset/size")
                data = base64.b64decode(payload, validate=True)
            except ValueError:
                out.malformed_count += 1
                continue
            out.chunks.append((parts[0], off, size, reset, data))
        elif line.startswith(_WORKSPACE):
            sid = line[len(_WORKSPACE):].strip()
            payload = lines[i].strip() if i < len(lines) else ""
            i += 1
            if not _SID.match(sid):
                out.malformed_count += 1
                continue
            try:
                out.workspaces[sid] = base64.b64decode(payload, validate=True)
            except ValueError:
                out.malformed_count += 1
        elif line.startswith(_META):
            parsed = _parse_incarnation_fields(line[len(_META):])
            if parsed is None:
                out.malformed_count += 1
            else:
                out.metadata[parsed[0]] = parsed[1]
        elif line.startswith(_UNCHANGED):
            parsed = _parse_incarnation_fields(line[len(_UNCHANGED):])
            if parsed is None:
                out.malformed_count += 1
            else:
                out.unchanged_updates[parsed[0]] = parsed[1]
        elif line.startswith(_MISSING):
            sid = line[len(_MISSING):].strip()
            if _SID.match(sid):
                out.missing_sids.add(sid)
            else:
                out.malformed_count += 1
        elif line.startswith(_INDEX_ENTRY):
            parts = line[len(_INDEX_ENTRY):].split(" ", 5)
            if len(parts) != 6 or not _SID.match(parts[0]):
                out.malformed_count += 1
                continue
            mt_ct = parts[5].split("|", 1)
            if len(mt_ct) != 2:
                out.malformed_count += 1
                continue
            try:
                dev, ino, size, ysec = int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
                if size < 0:
                    raise ValueError("negative size")
            except ValueError:
                out.malformed_count += 1
                continue
            out.discovered.append(
                DiscoveredSession(
                    sid=parts[0],
                    incarnation=FileIncarnation(
                        dev=dev, ino=ino, size=size, mtime=mt_ct[0], ctime=mt_ct[1],
                    ),
                    mtime_epoch=ysec,
                )
            )
        elif line.startswith(_PAGE):
            parts = line[len(_PAGE):].split()
            if len(parts) != 4 or parts[2] not in ("0", "1"):
                out.malformed_count += 1
                continue
            next_after = "" if parts[0] == "-" else parts[0]
            try:
                total, wrapped, inspected = int(parts[1]), parts[2] == "1", int(parts[3])
                if total < 0 or inspected < 0:
                    raise ValueError("negative page counts")
            except ValueError:
                out.malformed_count += 1
                continue
            out.page_progress = DiscoveryPageProgress(
                next_after_sid=next_after,
                total=total,
                wrapped=wrapped,
                inspected=inspected,
            )
        elif line.startswith(_ROOT_SIG):
            out.root_sig = line[len(_ROOT_SIG):].strip()
        elif line.startswith(_PROD_SIG):
            out.producer_sig = line[len(_PROD_SIG):].strip()
    return out


def parse_output(text: str) -> tuple[list[Chunk], dict[str, bytes], bool]:
    """``(chunks, workspaces, complete)``: each chunk is ``(sid, off, size, reset, data)``."""
    parsed = parse_indexed_output(text)
    return parsed.chunks, parsed.workspaces, parsed.complete
