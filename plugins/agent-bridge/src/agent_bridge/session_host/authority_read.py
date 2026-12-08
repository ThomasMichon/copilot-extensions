"""The one far-side reader of a Session Host authority file.

Every bridge path that reads a far-side authority file -- startup recovery,
the readiness poll after a launch, the host-owned stop and the read-only
probe -- classifies it through :data:`LOAD_SNIPPET`, so they cannot disagree
about what "absent" means:

* **absent** only when a lookup made relative to a directory held open
  reports a missing entry *and* the path to that directory, resolved again
  afterwards the way the launch resolves it (following symlinks), still names
  that same directory (device and inode). The authority directory is opened
  one component at a time from ``/``, each relative to the one before (with
  ``O_PATH`` where available, so a search-only ancestor such as a 0711 home
  walks as a path lookup does), and the file relative to the authority
  directory, so a missing component (a
  fresh or rebuilt home that never held the directory) or a missing file can
  be absent, and nothing else can;
* **unreadable** when the entry is a symlink (even a dangling one: the entry
  is never followed), a FIFO, a device or any other non-regular file, when it
  cannot be opened or read, or when a component cannot be opened for any
  other reason -- a dangling symlink (the link itself exists), a component
  that is not a directory, a permission error. The opens never block, so a
  FIFO cannot stall the reader. Every answer except unreadable is also
  re-checked as above: a directory replaced, or a linked home redirected or
  left dangling, between the lookups would otherwise report the old
  directory's missing or stale entry while the current path holds a live
  record, or call an entry missing whose directory is merely unreachable;
* **malformed** when it is larger than :data:`MAX_AUTHORITY_BYTES`, not UTF-8,
  not strict JSON (a repeated object name, a non-finite number, nesting deep
  enough to exhaust the parser) or not a JSON object;
* **present** otherwise.

Bridge-side, :func:`parse_authority_read` accepts exactly one reply shape;
anything else -- a non-zero exit, a reply that is not the single standalone
final line, an unknown status -- is unreadable, never absent. Callers keep
ownership for every answer other than a well-formed absent or present.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from typing import Any, Literal

from .ssh_destination import checked_remote_path
from .strict_json import StrictJsonError, strict_loads

READ_MARKER = "__AGENT_BRIDGE_SESSION_HOST_AUTHORITY__"

#: The largest authority file any reader accepts.
MAX_AUTHORITY_BYTES = 65536

AuthorityStatus = Literal["absent", "present", "unreadable", "malformed"]

#: Far-side Python defining ``load(name) -> (record, problem, text)``. The
#: embedding script must import ``json``, ``os`` and ``stat``; ``name`` is a
#: :func:`~.ssh_destination.checked_remote_path`. ``record`` is the parsed
#: object (``None`` on any problem), ``problem`` one of ``""``,
#: ``"authority absent"``, ``"authority unreadable"`` or
#: ``"authority malformed"``, and ``text`` the file's decoded text when present.
#: ``load`` is ``open_authority_dir(name) -> (fd, parent, leaf, problem)``
#: (``fd`` is ``None`` with a problem when the directory is not opened)
#: followed by ``load_at(fd, parent, leaf)``; a caller that acts on the file
#: afterwards (the stop's retirement) keeps ``fd`` open, performs every step
#: relative to it and checks ``still_names(parent, fd)`` before any answer.
#: ``strict_json(text)`` is the far-side twin of
#: :func:`~.strict_json.strict_loads`: any record the far side acts on rejects
#: a repeated name and a non-finite number exactly as the bridge does.
LOAD_SNIPPET = f"""
def _strict_pairs(pairs):
    value = {{}}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object name")
        value[key] = item
    return value


def _strict_constant(_value):
    raise ValueError("non-finite JSON number")


def _strict_float(text):
    number = float(text)
    if number - number != 0:
        raise ValueError("non-finite JSON number")
    return number


def strict_json(text):
    return json.loads(
        text, object_pairs_hook=_strict_pairs,
        parse_constant=_strict_constant, parse_float=_strict_float)


def still_names(path, fd):
    try:
        opened = os.fstat(fd)
        current = os.stat(path)
    except OSError:
        return False
    return (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)


def open_authority_dir(name):
    parent, _sep, leaf = name.rpartition("/")
    parent = parent or "/"
    # O_PATH needs only search permission, as a path lookup does, so a
    # search-only directory above the authority (a 0711 home) still walks.
    flags = os.O_DIRECTORY | (
        getattr(os, "O_PATH", 0) or os.O_RDONLY | os.O_NONBLOCK)
    try:
        fd = os.open("/", flags)
    except OSError:
        return None, parent, leaf, "authority unreadable"
    prefix = ""
    for part in [part for part in parent.split("/") if part]:
        try:
            child = os.open(part, flags, dir_fd=fd)
        except OSError as error:
            problem = "authority unreadable"
            if isinstance(error, FileNotFoundError):
                try:
                    os.lstat(part, dir_fd=fd)
                except FileNotFoundError:
                    if still_names(prefix or "/", fd):
                        problem = "authority absent"
                except OSError:
                    pass
            os.close(fd)
            return None, parent, leaf, problem
        os.close(fd)
        fd = child
        prefix += "/" + part
    return fd, parent, leaf, ""


def load_at(fd, parent, leaf):
    record, problem, text = _load_entry(fd, leaf)
    if problem != "authority unreadable" and not still_names(parent, fd):
        return None, "authority unreadable", ""
    return record, problem, text


def load(name):
    fd, parent, leaf, problem = open_authority_dir(name)
    if fd is None:
        return None, problem, ""
    try:
        return load_at(fd, parent, leaf)
    finally:
        os.close(fd)


def _load_entry(parent_fd, leaf):
    try:
        fd = os.open(
            leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, "authority absent", ""
    except OSError:
        return None, "authority unreadable", ""
    raw = b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "authority unreadable", ""
        while len(raw) <= {MAX_AUTHORITY_BYTES}:
            chunk = os.read(fd, {MAX_AUTHORITY_BYTES} + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    except OSError:
        return None, "authority unreadable", ""
    finally:
        os.close(fd)
    if len(raw) > {MAX_AUTHORITY_BYTES}:
        return None, "authority malformed", ""
    try:
        text = raw.decode("utf-8")
        record = strict_json(text)
    except (ValueError, RecursionError):
        return None, "authority malformed", ""
    if not isinstance(record, dict):
        return None, "authority malformed", ""
    return record, "", text
"""

# The record travels as its original text, so the far side never re-encodes
# (and can never fail to re-encode) a record it has just parsed.
_READ_SCRIPT = """
import json
import os
import stat
import sys
""" + LOAD_SNIPPET + """
args = json.loads(ARGS)
record, problem, text = load(args["path"])
status = problem.rsplit(" ", 1)[-1] if record is None else "present"
sys.stdout.write(args["marker"] + json.dumps(
    {"authority": status, "record": text if record is not None else None}))
"""


@dataclass(frozen=True)
class AuthorityRead:
    """One classified read; ``record`` is set only when ``status`` is present."""

    status: AuthorityStatus
    record: dict[str, Any] | None = None


def authority_read_command(path: str) -> str:
    """Far-side command reading the authority file at ``path``.

    ``path`` must be a :func:`~.ssh_destination.checked_remote_path`; anything
    else raises ``ValueError`` before a command is built.
    """
    checked_remote_path(path)
    args = json.dumps({"marker": READ_MARKER, "path": path})
    script = f"ARGS = {args!r}\n{_READ_SCRIPT}"
    return f"python3 -I -S -c {shlex.quote(script)}"


def final_verdict(output: str | None, marker: str) -> str | None:
    """The text after ``marker`` on the reply's final line, else ``None``.

    The verdict must be the reply's one standalone final line: it starts with
    ``marker`` (one trailing newline aside), and no earlier line contains
    ``marker`` -- a diagnostic line that embeds it, or a second verdict,
    makes the reply unusable. Only these framing lines are checked: the
    verdict body is single-line JSON, so text it carries (a record whose
    ``cwd`` names the marker) is never mistaken for framing. Anything after
    the verdict is never read as one. Callers pass the far side's stdout
    untrimmed.
    """
    text = output or ""
    if text.endswith("\n"):
        text = text[:-1]
    earlier, _sep, final = text.rpartition("\n")
    if not final.startswith(marker) or marker in earlier:
        return None
    return final[len(marker):]


def _json_object(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = strict_loads(text)
    except StrictJsonError:
        return None
    return value if isinstance(value, dict) else None


def parse_authority_read(returncode: object, output: object) -> AuthorityRead:
    """Classify one :func:`authority_read_command` reply.

    Only a reply whose single final line is a well-formed verdict can be
    absent or present; every other reply is unreadable.
    """
    unreadable = AuthorityRead("unreadable")
    if returncode != 0 or not isinstance(output, str):
        return unreadable
    reply = _json_object(final_verdict(output, READ_MARKER))
    if reply is None or set(reply) != {"authority", "record"}:
        return unreadable
    status, text = reply["authority"], reply["record"]
    if status in ("absent", "unreadable", "malformed") and text is None:
        return AuthorityRead(status)
    if status == "present":
        record = _json_object(text)
        # A JSON escape can carry a lone surrogate; count it, never raise.
        if record is not None and len(
            str(text).encode("utf-8", "surrogatepass")
        ) <= MAX_AUTHORITY_BYTES:
            return AuthorityRead("present", record)
        return AuthorityRead("malformed")
    return unreadable
