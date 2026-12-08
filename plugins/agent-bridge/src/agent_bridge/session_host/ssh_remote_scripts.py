"""POSIX shell scripts the far-side mesh SSH transport runs, and their replies.

Everything here is pure text: building a script never touches a connection.

* :func:`home_command` / :func:`parse_home_reply` -- read the far side's home
  and machine id, exactly as printed.
* :func:`identity_guard` / :func:`identity_mismatch` -- re-check that machine
  id and home in the same remote invocation as every later command.
* :func:`install_script` / :func:`verify_script` -- install a file only if it
  arrives intact (size and SHA-256), never into a directory or through a
  symlink, and check a cached copy before reuse.
* :func:`private_directory_check` / :func:`private_directory_script` -- check
  (read-only) or create a directory private to this account, walking every
  symlink on the way to it.

Every far-side path is absolute and normalized
(:func:`~.ssh_destination.checked_remote_path`) and shell-quoted.
"""

from __future__ import annotations

import hashlib
import posixpath
import shlex
from collections.abc import Sequence
from pathlib import Path

from .ssh_destination import checked_remote_path, machine_id_of

#: Last line of the home/machine-id reply. ssh-manager drops trailing
#: whitespace from stdout, so the values are followed by this marker line and
#: read exactly as printed: a home ending in a space keeps it.
HOME_END_MARKER = "__AGENT_BRIDGE_HOME_END__"
#: Where the far side's machine id is read from, first readable file wins.
MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")


def machine_id_reads(machine_id_paths: Sequence[str]) -> str:
    """Shell expression printing the first readable machine-id file, else nothing."""
    reads = " || ".join(f"cat {shlex.quote(path)} 2>/dev/null" for path in machine_id_paths)
    return f"{reads} || true"


def home_command(machine_id_paths: Sequence[str] = MACHINE_ID_PATHS) -> str:
    """The POSIX shell command whose reply :func:`parse_home_reply` reads.

    Every field is printed by ``printf '%s\\n'`` on its own line, so the reply
    is always exactly three lines: the home, the machine id (empty when no
    file is readable) and :data:`HOME_END_MARKER`. Command substitution drops
    any trailing newlines from the captured machine-id file and ``printf``
    adds exactly one, so the id line ends the same whether or not the file
    ends in a newline and never runs into the marker. Other whitespace is
    kept for the caller to reject.
    """
    return (
        "printf '%s\\n' \"$HOME\"; "
        f"printf '%s\\n' \"$({machine_id_reads(machine_id_paths)})\"; "
        f"printf '%s\\n' {HOME_END_MARKER}"
    )


HOME_COMMAND = home_command()

#: Exit status of :func:`identity_guard` when the far side is not the machine
#: and home this transport verified (with :data:`IDENTITY_MISMATCH_MARKER` on
#: stderr, which tells it apart from a command's own exit 96).
IDENTITY_MISMATCH_EXIT = 96
IDENTITY_MISMATCH_MARKER = "__AGENT_BRIDGE_IDENTITY_MISMATCH__"


def identity_guard(
    machine_id: str, home: str, machine_id_paths: Sequence[str] = MACHINE_ID_PATHS,
) -> str:
    """One POSIX shell line refusing to continue on any other machine or home.

    Prefixed to every command after verification, so the identity check runs
    in the same remote invocation as the command: whichever connection carries
    it (a replacement ControlMaster, or one fresh connection per command when
    ssh-manager cannot multiplex) the command only runs where the machine id
    and ``$HOME`` still equal the verified ones (``$HOME`` with or without one
    trailing ``/``). Otherwise it prints :data:`IDENTITY_MISMATCH_MARKER` on
    stderr and exits :data:`IDENTITY_MISMATCH_EXIT` before the command. Only
    ``cat`` reads files, so the command still receives stdin. Both values are
    shell-quoted; neither is secret (the machine id is world-readable, the
    home is in the far side's passwd, and both are already in the bridge's
    own host-index record).
    """
    if not machine_id_of(machine_id) or not is_home(home):
        raise ValueError("an identity guard needs a verified machine id and home")
    quoted = shlex.quote(home)
    with_slash = shlex.quote(f"{home}/")
    return (
        f"__agent_bridge_mid=$({machine_id_reads(machine_id_paths)}); "
        f'[ "$__agent_bridge_mid" = {shlex.quote(machine_id)} ] && '
        f'case "$HOME" in {quoted}|{with_slash}) :;; *) false;; esac || '
        f"{{ printf '%s\\n' {IDENTITY_MISMATCH_MARKER} >&2; "
        f"exit {IDENTITY_MISMATCH_EXIT}; }}; "
        "unset __agent_bridge_mid"
    )


def identity_mismatch(rc: int, err: str) -> bool:
    """Whether a guarded command's result is :func:`identity_guard` refusing."""
    return rc == IDENTITY_MISMATCH_EXIT and IDENTITY_MISMATCH_MARKER in err.splitlines()


#: ``push_file`` exit status: the copy's size or SHA-256 differs from the source.
COPY_CORRUPT_EXIT = 97
#: ``push_file`` exit status: the far side has no tool to compute a SHA-256.
COPY_UNVERIFIABLE_EXIT = 98
#: ``push_file`` exit status: the destination is a directory or a symlink.
COPY_DESTINATION_EXIT = 99
#: ``verify_file`` replies (exactly one line).
VERIFY_MATCH = "__AGENT_BRIDGE_FILE_MATCH__"
VERIFY_MISMATCH = "__AGENT_BRIDGE_FILE_MISMATCH__"
VERIFY_UNVERIFIABLE = "__AGENT_BRIDGE_FILE_UNVERIFIABLE__"
#: The file's directory is a symlink or belongs to another account.
VERIFY_UNSAFE = "__AGENT_BRIDGE_FILE_UNSAFE__"
_PY_SHA256 = "import hashlib,sys;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"


def read_and_digest(local_path: str) -> tuple[bytes, int, str]:
    payload = Path(local_path).read_bytes()
    return payload, len(payload), hashlib.sha256(payload).hexdigest()


def sh_command(script: str) -> str:
    """Run ``script`` under ``sh`` whatever the login shell; stdin is passed on."""
    return f"sh -c {shlex.quote(script)}"


def _digest_lines(source: str, unavailable: str) -> str:
    """Set ``digest`` to the SHA-256 of ``source`` (a quoted shell word).

    Uses ``sha256sum``, ``shasum -a 256`` or ``python3`` (which the Session
    Host itself requires), first found wins; ``unavailable`` runs when none
    exists or the tool fails.
    """
    return (
        "if command -v sha256sum >/dev/null 2>&1; then\n"
        f"  digest=$(sha256sum < {source}) || {unavailable}\n"
        "elif command -v shasum >/dev/null 2>&1; then\n"
        f"  digest=$(shasum -a 256 < {source}) || {unavailable}\n"
        "elif command -v python3 >/dev/null 2>&1; then\n"
        f"  digest=$(python3 -I -S -c {shlex.quote(_PY_SHA256)} < {source}) || {unavailable}\n"
        f"else\n  {unavailable}\nfi\n"
        'digest=${digest%% *}\n'
    )


#: Shell helpers for :func:`_private_directory`. ``foreign P`` is true when
#: ``P`` itself (never what a symlink names) belongs to an account other than
#: root and this one, or cannot be inspected. ``shared P`` is also true when
#: another account could rename or replace entries in ``P`` (group or world
#: writable without the sticky bit). ``walk P`` follows ``P`` from ``/`` one
#: component at a time, as the kernel resolves it: every directory it passes
#: through must not be shared, and every symlink must not be foreign before
#: its target is read and followed (relative to the directory holding it, at
#: most 40 links). Links ``pwd -P`` would resolve silently are judged on the
#: way, so a link in a sticky directory that another account owns is refused
#: even when it leads somewhere safe. A missing tail ends the walk (a later
#: ``mkdir -p`` creates it below the checked directory) unless it climbs with
#: ``..``. ``walk`` fails on anything unsafe or unreadable.
_PATH_CHECK = (
    "uid=$(id -u) || exit $?\n"
    "foreign() {\n"
    '  o=$(find "$1" -prune ! -user 0 ! -user "$uid" -print) || return 0\n'
    '  [ -n "$o" ]\n'
    "}\n"
    "shared() {\n"
    '  foreign "$1" && return 0\n'
    '  o=$(find "$1" -prune \\( -perm -0020 -o -perm -0002 \\) ! -perm -1000 -print)'
    " || return 0\n"
    '  [ -n "$o" ]\n'
    "}\n"
    "walk() {\n"
    "  rest=$1 cur= hops=0\n"
    "  shared / && return 1\n"
    "  while :; do\n"
    "    case $rest in\n"
    "      /*) rest=${rest#/}; continue ;;\n"
    "      '') return 0 ;;\n"
    "    esac\n"
    '    c=${rest%%/*}; rest=${rest#"$c"}\n'
    "    case $c in\n"
    "      .) continue ;;\n"
    "      ..) cur=${cur%/*}; continue ;;\n"
    "    esac\n"
    "    p=$cur/$c\n"
    '    if [ -L "$p" ]; then\n'
    "      hops=$((hops + 1)); [ \"$hops\" -le 40 ] || return 1\n"
    '      foreign "$p" && return 1\n'
    '      t=$(readlink "$p" && printf x) || return 1\n'
    "      t=${t%x}; t=${t%?}\n"
    '      [ -n "$t" ] || return 1\n'
    "      case $t in /*) cur= ;; esac\n"
    "      rest=$t$rest\n"
    '    elif [ -e "$p" ]; then\n'
    '      shared "$p" && return 1\n'
    "      cur=$p\n"
    "    else\n"
    '      case "$rest/" in */./*|*/../*) return 1 ;; esac\n'
    "      return 0\n"
    "    fi\n"
    "  done\n"
    "}\n"
)


def private_file_path(path: object) -> str:
    """``path`` if :func:`checked_remote_path` accepts it and its directory is not ``/``.

    Its directory is created and made ``0700`` (see :func:`_private_directory`);
    doing that to ``/`` would lock every other account out of the filesystem.
    """
    checked = checked_remote_path(path)
    if posixpath.dirname(checked) == "/":
        raise ValueError("refusing to place a far-side Session Host file directly below /")
    return checked


def _directory_checks(quoted: str, refuse: str) -> str:
    """Refuse unless an existing ``quoted`` is a real directory only this account can write."""
    return (
        f"if [ -L {quoted} ] || [ ! -d {quoted} ] || [ ! -O {quoted} ]; then {refuse}; fi\n"
        f"o=$(find {quoted} -prune \\( -perm -0020 -o -perm -0002 \\) -print) || exit $?\n"
        f'[ -z "$o" ] || {refuse}\n'
    )


def _private_directory(path: str, refuse: str) -> str:
    """Create ``path``'s directory private to this account, or run ``refuse``.

    No account but root and this one may be able to replace the directory or
    anything on the way to it: the path is walked link by link (``walk`` in
    :data:`_PATH_CHECK`) before anything is created and again afterwards. The
    directory itself must be a real directory, not a symlink, that this
    account owns and nobody else can write: a cache another account could
    write may hold files it can still change, so it is refused, never
    repaired. It is then made ``0700``. ``path`` is checked by
    :func:`private_file_path`.
    """
    directory = posixpath.dirname(private_file_path(path))
    quoted = shlex.quote(directory)
    return (
        "umask 077\n"
        + _PATH_CHECK
        + f"walk {quoted} || {refuse}\n"
        f"mkdir -p {quoted} || exit $?\n"
        f"walk {quoted} || {refuse}\n"
        + _directory_checks(quoted, refuse)
        + f"chmod 700 {quoted} || exit $?\n"
    )


#: :func:`private_directory_check` / :func:`private_directory_script` replies.
DIRECTORY_SAFE = "__AGENT_BRIDGE_DIRECTORY_SAFE__"
DIRECTORY_UNSAFE = "__AGENT_BRIDGE_DIRECTORY_UNSAFE__"


def private_directory_check(path: str) -> str:
    """Read-only POSIX script: may ``path``'s directory hold this account's private files?

    Prints :data:`DIRECTORY_SAFE` when the walk to the directory (see
    :data:`_PATH_CHECK`) finds nothing another account could replace and the
    directory, if it exists, passes :func:`_private_directory`'s own checks;
    otherwise :data:`DIRECTORY_UNSAFE`. Creates and changes nothing.
    """
    directory = posixpath.dirname(private_file_path(path))
    quoted = shlex.quote(directory)
    refuse = f"{{ echo {DIRECTORY_UNSAFE}; exit 0; }}"
    return (
        _PATH_CHECK
        + f"walk {quoted} || {refuse}\n"
        + f"if [ -e {quoted} ] || [ -L {quoted} ]; then\n"
        + _directory_checks(quoted, refuse)
        + f"fi\necho {DIRECTORY_SAFE}\n"
    )


def private_directory_script(path: str) -> str:
    """POSIX script creating ``path``'s directory as :func:`_private_directory` does.

    Prints :data:`DIRECTORY_SAFE` once the directory is private, else
    :data:`DIRECTORY_UNSAFE` (nothing is created below an unsafe ancestor).
    """
    return (
        _private_directory(path, f"{{ echo {DIRECTORY_UNSAFE}; exit 0; }}")
        + f"echo {DIRECTORY_SAFE}\n"
    )


def install_script(path: str, size: int, digest: str) -> str:
    """POSIX script installing stdin at ``path`` only if it arrives intact.

    The bytes go to a private temporary file next to ``path``; its size and
    SHA-256 must equal ``size``/``digest`` before ``mv`` renames it into
    place. ``path`` must not be a directory or a symlink: ``mv`` would move
    the file *into* a directory (or the directory a symlink names) and still
    succeed. Its directory must be a real directory this account owns; it is
    made ``0700``. Any failure removes the temporary file: a size or digest
    mismatch exits :data:`COPY_CORRUPT_EXIT`, a missing hash tool
    :data:`COPY_UNVERIFIABLE_EXIT`, a directory or symlink destination (or a
    symlinked or foreign directory) :data:`COPY_DESTINATION_EXIT`, anything
    else with its own status.
    """
    target = shlex.quote(private_file_path(path))
    return (
        _private_directory(path, f"exit {COPY_DESTINATION_EXIT}")
        + f"tmp={shlex.quote(f'{path}.tmp.')}$$\n"
        'fail() { rm -f "$tmp"; exit "$1"; }\n'
        'cat > "$tmp" || fail $?\n'
        'chmod 600 "$tmp" || fail $?\n'
        "size=$(wc -c < \"$tmp\" | tr -d '[:space:]')\n"
        f'[ "$size" = {int(size)} ] || fail {COPY_CORRUPT_EXIT}\n'
        + _digest_lines('"$tmp"', f"fail {COPY_UNVERIFIABLE_EXIT}")
        + f'[ "$digest" = {shlex.quote(digest)} ] || fail {COPY_CORRUPT_EXIT}\n'
        f"if [ -d {target} ] || [ -L {target} ]; then fail {COPY_DESTINATION_EXIT}; fi\n"
        f'mv -f "$tmp" {target} || fail $?\n'
    )


def verify_script(path: str, size: int, digest: str) -> str:
    """POSIX script printing whether ``path`` has ``size`` bytes and ``digest``.

    Prints exactly one of :data:`VERIFY_MATCH`, :data:`VERIFY_MISMATCH` (also
    for a missing, non-regular, symlinked or unreadable file),
    :data:`VERIFY_UNVERIFIABLE` or :data:`VERIFY_UNSAFE`.

    A cached file is reused without being copied again, so this is also where
    its directory is made private: it is created if missing, must be a real
    directory this account owns (else :data:`VERIFY_UNSAFE`), and is made
    ``0700`` before anything is compared. A symlink at ``path`` is never
    followed; it reads as a mismatch, which the copy then refuses to replace.
    """
    target = shlex.quote(private_file_path(path))
    return (
        _private_directory(path, f"{{ echo {VERIFY_UNSAFE}; exit 0; }}")
        + f"[ -L {target} ] && {{ echo {VERIFY_MISMATCH}; exit 0; }}\n"
        f"[ -f {target} ] && [ -r {target} ] || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n"
        f'o=$(find {target} -prune -type f -user "$uid" -links 1 '
        f"! -perm -0020 ! -perm -0002 -print) || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n"
        f'[ -n "$o" ] || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n'
        f"size=$(wc -c < {target} | tr -d '[:space:]')\n"
        f'[ "$size" = {int(size)} ] || {{ echo {VERIFY_MISMATCH}; exit 0; }}\n'
        + _digest_lines(target, f"{{ echo {VERIFY_UNVERIFIABLE}; exit 0; }}")
        + f'if [ "$digest" = {shlex.quote(digest)} ]; then echo {VERIFY_MATCH}; '
        f"else echo {VERIFY_MISMATCH}; fi\n"
    )


def parse_home_reply(out: object) -> tuple[str, str] | None:
    """``(home, machine_id)`` lines exactly as the far side printed them.

    The reply is exactly the three lines :func:`home_command` prints: the
    home, the machine id (empty when unreadable) and the
    :data:`HOME_END_MARKER` line. Any other shape (truncated output, a missing
    or glued marker, a missing or extra line) is ``None``. Nothing is stripped
    here: the caller validates both values as received.
    """
    if not isinstance(out, str):
        return None
    body = out[:-1] if out.endswith("\n") else out
    if not body.endswith(f"\n{HOME_END_MARKER}"):
        return None
    lines = body[: -len(HOME_END_MARKER)].split("\n")
    if len(lines) == 3 and lines[2] == "":
        return lines[0], lines[1]
    return None


def is_remote_path(path: object) -> bool:
    """Whether :func:`checked_remote_path` accepts ``path`` unchanged."""
    try:
        return checked_remote_path(path) == path
    except ValueError:
        return False


def is_home(home: str) -> bool:
    """A usable far-side home: absolute, normalized and never ``/`` itself.

    A home of ``/`` would put the Host's state directly below the filesystem
    root (``/.cache/...``), outside any per-user directory.
    """
    return is_remote_path(home)
