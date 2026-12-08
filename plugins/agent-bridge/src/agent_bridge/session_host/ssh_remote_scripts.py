"""Commands the bridge runs on a mesh SSH far side, and their replies.

Everything here is pure text: building a script never touches a connection.

* :func:`home_command` / :func:`parse_home_reply` -- read the far side's home
  and machine id, exactly as printed.
* :func:`identity_guard` / :func:`identity_mismatch` -- re-check that machine
  id and home in the same remote invocation as every later command.
* :func:`install_script` / :func:`verify_script` -- install a file only if it
  arrives intact (size and SHA-256), never into a directory or through a
  symlink, and check a cached copy before reuse.
* :func:`private_directory_check` / :func:`private_directory_script` -- check
  (read-only) or create a directory private to this account.

The last four run one small ``python3`` helper (:data:`_FS_HELPER`) instead
of shell path tests: it walks the path one component at a time through
directory file descriptors, so what it checks is what it then uses. Every
far-side path is absolute and normalized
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
#: ``push_file`` exit status: the far side has no ``python3`` to check the copy.
COPY_UNVERIFIABLE_EXIT = 98
#: ``push_file`` exit status: the destination is a directory or a symlink, or
#: its directory is not private to this account.
COPY_DESTINATION_EXIT = 99
#: ``verify_file`` replies (exactly one line).
VERIFY_MATCH = "__AGENT_BRIDGE_FILE_MATCH__"
VERIFY_MISMATCH = "__AGENT_BRIDGE_FILE_MISMATCH__"
VERIFY_UNVERIFIABLE = "__AGENT_BRIDGE_FILE_UNVERIFIABLE__"
#: The file's directory, or something on the way to it, is not private to
#: this account.
VERIFY_UNSAFE = "__AGENT_BRIDGE_FILE_UNSAFE__"
#: :func:`private_directory_check` / :func:`private_directory_script` replies.
DIRECTORY_SAFE = "__AGENT_BRIDGE_DIRECTORY_SAFE__"
DIRECTORY_UNSAFE = "__AGENT_BRIDGE_DIRECTORY_UNSAFE__"


def read_and_digest(local_path: str) -> tuple[bytes, int, str]:
    payload = Path(local_path).read_bytes()
    return payload, len(payload), hashlib.sha256(payload).hexdigest()


def sh_command(script: str) -> str:
    """Run ``script`` under ``sh`` whatever the login shell; stdin is passed on."""
    return f"sh -c {shlex.quote(script)}"


#: The far-side filesystem helper (run as ``python3 -I -S -c``). Every path
#: the bridge creates or reads below the far-side home goes through it, one
#: directory file descriptor at a time, so nothing is ever looked up by name
#: twice:
#:
#: * ``walk`` resolves a directory from ``/`` as the kernel would, component
#:   by component with ``lstat``/``open(O_DIRECTORY|O_NOFOLLOW)`` (``O_PATH``
#:   where available, so only search permission is needed) relative to the
#:   directory already opened. A directory it passes through must belong
#:   to root or this account and, if group or world writable, be sticky
#:   (otherwise another account could rename or replace its entries); an
#:   opened directory must be the one ``lstat`` saw. A symlink on the way
#:   must belong to root or this account before its target is read and
#:   followed (relative to the directory holding it; at most 40 links); an
#:   empty target is refused, and so is a symlink as the last component (the
#:   directory itself is never a symlink).
#:   A missing component ends a read-only walk -- unless what remains climbs
#:   with ``.``/``..`` -- or, when creating, is made ``0700`` with ``mkdir``
#:   below the checked directory and then checked like any other (one that
#:   appears first is checked instead, never trusted). A symlink whose target
#:   is missing is refused, never created through. Anything else, including
#:   a component that cannot be read, is refused.
#: * The directory reached must be a real directory other than ``/`` that
#:   this account owns and nobody else can write; it is refused, never
#:   repaired, otherwise, and made ``0700`` (``fchmod``) when creating.
#: * ``verify`` opens the file with ``O_NOFOLLOW`` below that directory: only
#:   a regular file this account owns, with one link and no group or world
#:   write, of the expected size and SHA-256 matches.
#: * ``install`` streams stdin into an exclusive ``0600`` temporary file in
#:   that directory, checks size and SHA-256, and renames it into place
#:   (``rename`` relative to the directory file descriptor) unless the
#:   destination is a directory or a symlink.
_FS_HELPER = """
import hashlib
import os
import stat
import sys

UID = os.getuid()
# A directory is walked through with an O_PATH descriptor where the kernel
# has one: like the kernel's own lookup it needs only search permission.
DIR = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY


class Unsafe(Exception):
    pass


def shared(st):
    if st.st_uid not in (0, UID):
        return True
    return bool(st.st_mode & 0o022) and not st.st_mode & stat.S_ISVTX


def close_all(fds):
    while fds:
        os.close(fds.pop())


def walk(path, create):
    stack = [os.open("/", DIR)]
    try:
        if shared(os.fstat(stack[0])):
            raise Unsafe
        parts = path.split("/")
        # How many leading entries of ``parts`` came from a symlink's target.
        linked = 0
        hops = 0
        while parts:
            name = parts.pop(0)
            from_link = linked > 0
            linked = max(linked - 1, 0)
            if name in ("", "."):
                continue
            if name == "..":
                if len(stack) > 1:
                    os.close(stack.pop())
                continue
            cur = stack[-1]
            st = None
            for _attempt in range(3):
                try:
                    st = os.lstat(name, dir_fd=cur)
                    break
                except FileNotFoundError:
                    # A dangling symlink is refused, never created through.
                    if from_link:
                        raise Unsafe
                    if not create:
                        if "." in parts or ".." in parts:
                            raise Unsafe
                        return None
                    try:
                        os.mkdir(name, 0o700, dir_fd=cur)
                    except FileExistsError:
                        pass
                    except OSError:
                        raise Unsafe
                except OSError:
                    raise Unsafe
            if st is None:
                raise Unsafe
            if stat.S_ISLNK(st.st_mode):
                hops += 1
                # The directory itself is never a symlink, only the way to it.
                if not parts or hops > 40 or st.st_uid not in (0, UID):
                    raise Unsafe
                try:
                    target = os.readlink(name, dir_fd=cur)
                except OSError:
                    raise Unsafe
                if not target:
                    raise Unsafe
                if target.startswith("/"):
                    close_all(stack[1:])
                    del stack[1:]
                added = target.split("/")
                parts = added + parts
                linked += len(added)
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise Unsafe
            try:
                fd = os.open(name, DIR | os.O_NOFOLLOW, dir_fd=cur)
            except OSError:
                raise Unsafe
            stack.append(fd)
            got = os.fstat(fd)
            if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino) or shared(got):
                raise Unsafe
        if len(stack) < 2:
            raise Unsafe
        got = os.fstat(stack[-1])
        if got.st_uid != UID or got.st_mode & 0o022:
            raise Unsafe
        if create:
            fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=stack[-1])
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (got.st_dev, got.st_ino):
                    raise Unsafe
                os.fchmod(fd, 0o700)
            finally:
                os.close(fd)
        return stack.pop()
    finally:
        close_all(stack)


def blocked(directory, name):
    try:
        st = os.lstat(name, dir_fd=directory)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)


def verify(directory, name, size, digest):
    try:
        st = os.lstat(name, dir_fd=directory)
        if (
            not stat.S_ISREG(st.st_mode) or st.st_uid != UID or st.st_nlink != 1
            or st.st_mode & 0o022 or st.st_size != size
        ):
            return VERIFY_MISMATCH
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as handle:
            got = os.fstat(handle.fileno())
            if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
                return VERIFY_MISMATCH
            hasher = hashlib.sha256()
            count = 0
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                hasher.update(chunk)
                count += len(chunk)
    except OSError:
        return VERIFY_MISMATCH
    if count == size and hasher.hexdigest() == digest:
        return VERIFY_MATCH
    return VERIFY_MISMATCH


def install(directory, name, size, digest):
    if blocked(directory, name):
        return COPY_DESTINATION_EXIT
    tmp = "%s.tmp.%d" % (name, os.getpid())
    try:
        os.unlink(tmp, dir_fd=directory)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600, dir_fd=directory)
    try:
        hasher = hashlib.sha256()
        count = 0
        with os.fdopen(fd, "wb") as out:
            for chunk in iter(lambda: sys.stdin.buffer.read(1 << 20), b""):
                hasher.update(chunk)
                count += len(chunk)
                out.write(chunk)
            os.fchmod(out.fileno(), 0o600)
        if count != size or hasher.hexdigest() != digest:
            code = COPY_CORRUPT_EXIT
        elif blocked(directory, name):
            code = COPY_DESTINATION_EXIT
        else:
            os.rename(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
            return 0
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=directory)
        except OSError:
            pass
        raise
    os.unlink(tmp, dir_fd=directory)
    return code


def main(argv):
    mode, path = argv[0], argv[1]
    create = mode != "check"
    try:
        directory = walk(path, create)
    except Unsafe:
        if mode == "install":
            return COPY_DESTINATION_EXIT
        print(VERIFY_UNSAFE if mode == "verify" else DIRECTORY_UNSAFE)
        return 0
    if mode in ("check", "create"):
        if directory is not None:
            os.close(directory)
        print(DIRECTORY_SAFE)
        return 0
    try:
        name, size, digest = argv[2], int(argv[3]), argv[4]
        if mode == "verify":
            print(verify(directory, name, size, digest))
            return 0
        return install(directory, name, size, digest)
    finally:
        os.close(directory)


try:
    sys.exit(main(sys.argv[1:]))
except OSError:
    sys.exit(1)
"""


def _helper(mode: str, path: str, *args: str, missing: str) -> str:
    """POSIX script running :data:`_FS_HELPER` in ``mode`` for ``path``'s directory.

    ``missing`` runs when the far side has no ``python3`` (which the Session
    Host itself requires). The helper inherits stdin and runs under ``umask
    077``. ``path`` is checked by :func:`private_file_path`; the helper gets
    its directory and, for ``verify``/``install``, its file name.
    """
    checked = private_file_path(path)
    words = [mode, posixpath.dirname(checked)]
    if args:
        words += [posixpath.basename(checked), *args]
    constants = "".join(
        f"{name} = {value!r}\n" for name, value in (
            ("COPY_CORRUPT_EXIT", COPY_CORRUPT_EXIT),
            ("COPY_DESTINATION_EXIT", COPY_DESTINATION_EXIT),
            ("VERIFY_MATCH", VERIFY_MATCH),
            ("VERIFY_MISMATCH", VERIFY_MISMATCH),
            ("VERIFY_UNSAFE", VERIFY_UNSAFE),
            ("DIRECTORY_SAFE", DIRECTORY_SAFE),
            ("DIRECTORY_UNSAFE", DIRECTORY_UNSAFE),
        )
    )
    return (
        f"command -v python3 >/dev/null 2>&1 || {missing}\n"
        "umask 077\n"
        f"exec python3 -I -S -c {shlex.quote(constants + _FS_HELPER)} "
        + " ".join(shlex.quote(word) for word in words) + "\n"
    )


def private_file_path(path: object) -> str:
    """``path`` if :func:`checked_remote_path` accepts it and its directory is not ``/``.

    Its directory is created and made ``0700`` (see :data:`_FS_HELPER`);
    doing that to ``/`` would lock every other account out of the filesystem.
    """
    checked = checked_remote_path(path)
    if posixpath.dirname(checked) == "/":
        raise ValueError("refusing to place a far-side Session Host file directly below /")
    return checked


def private_directory_check(path: str) -> str:
    """Read-only POSIX script: may ``path``'s directory hold this account's private files?

    Prints :data:`DIRECTORY_SAFE` when the walk to the directory (see
    :data:`_FS_HELPER`) finds nothing another account could replace and the
    directory, if it exists, is a real directory this account owns and
    nobody else can write; otherwise :data:`DIRECTORY_UNSAFE`. Creates and
    changes nothing. Without ``python3`` or on an unexpected error it exits
    non-zero with no reply.
    """
    return _helper("check", path, missing=f"exit {COPY_UNVERIFIABLE_EXIT}")


def private_directory_script(path: str) -> str:
    """POSIX script creating ``path``'s directory private to this account.

    Prints :data:`DIRECTORY_SAFE` once the directory is a private ``0700``
    directory (see :data:`_FS_HELPER`), else :data:`DIRECTORY_UNSAFE`
    (nothing is created below an unsafe ancestor). Without ``python3`` or on
    an unexpected error it exits non-zero with no reply.
    """
    return _helper("create", path, missing=f"exit {COPY_UNVERIFIABLE_EXIT}")


def install_script(path: str, size: int, digest: str) -> str:
    """POSIX script installing stdin at ``path`` only if it arrives intact.

    The bytes go to an exclusive ``0600`` temporary file next to ``path``;
    its size and SHA-256 must equal ``size``/``digest`` before it is renamed
    into place. ``path`` must not be a directory or a symlink. Its directory
    is made private first (see :data:`_FS_HELPER`). Any failure removes the
    temporary file: a size or digest mismatch exits :data:`COPY_CORRUPT_EXIT`,
    a missing ``python3`` :data:`COPY_UNVERIFIABLE_EXIT`, a directory or
    symlink destination (or a directory, or anything on the way to it, that
    is not private) :data:`COPY_DESTINATION_EXIT`, anything else non-zero.
    """
    return _helper(
        "install", path, str(int(size)), digest,
        missing=f"exit {COPY_UNVERIFIABLE_EXIT}",
    )


def verify_script(path: str, size: int, digest: str) -> str:
    """POSIX script printing whether ``path`` has ``size`` bytes and ``digest``.

    Prints exactly one of :data:`VERIFY_MATCH`, :data:`VERIFY_MISMATCH` (also
    for a missing, non-regular, symlinked, shared or unreadable file),
    :data:`VERIFY_UNVERIFIABLE` (no ``python3``) or :data:`VERIFY_UNSAFE`.

    A cached file is reused without being copied again, so this is also where
    its directory is made private (see :data:`_FS_HELPER`) before anything is
    compared. A symlink at ``path`` is never followed; it reads as a
    mismatch, which the copy then refuses to replace.
    """
    return _helper(
        "verify", path, str(int(size)), digest,
        missing=f"{{ echo {VERIFY_UNVERIFIABLE}; exit 0; }}",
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
