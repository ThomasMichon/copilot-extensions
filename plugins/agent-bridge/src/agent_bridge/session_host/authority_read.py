"""The one far-side reader of a Session Host authority file.

Every bridge path that reads a far-side authority file -- startup recovery,
the readiness poll after a launch, the host-owned stop and the read-only
probe -- classifies it through :data:`LOAD_SNIPPET`, so they cannot disagree
about what "absent" means:

* **absent** only when the entry provably does not exist: the parent
  directory is opened first and the entry is then opened relative to that
  directory, so only the entry's own lookup can report it missing. A parent
  that does not resolve is absent only when its first unresolved component is
  itself a missing entry of an existing directory (a fresh or rebuilt home
  that never held the directory);
* **unreadable** when the entry is a symlink (even a dangling one: the entry
  is never followed), a FIFO, a device or any other non-regular file, when it
  cannot be opened or read, or when the parent cannot be opened for any other
  reason -- a dangling symlink on the way to it, a component that is not a
  directory, a permission error. The open never blocks, so a FIFO cannot stall
  the reader. Any answer read from the opened directory is also unreadable
  unless the parent path, resolved again afterwards the way the launch
  resolves it (following symlinks), still names that same directory (device
  and inode): a directory replaced, or a linked home redirected, between the
  two lookups would otherwise report the old directory's missing or stale
  entry while the current path holds a live record;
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


def _never_existed(path):
    prefix = ""
    for part in path.split("/")[1:]:
        prefix += "/" + part
        try:
            os.stat(prefix)
        except FileNotFoundError:
            try:
                os.lstat(prefix)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return False
        except OSError:
            return False
    return False


def _names_directory(path, fd):
    try:
        opened = os.fstat(fd)
        current = os.stat(path)
    except OSError:
        return False
    return (opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)


def load(name):
    parent, _sep, leaf = name.rpartition("/")
    parent = parent or "/"
    try:
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        if _never_existed(parent):
            return None, "authority absent", ""
        return None, "authority unreadable", ""
    except OSError:
        return None, "authority unreadable", ""
    try:
        record, problem, text = _load_entry(parent_fd, leaf)
        if problem != "authority unreadable" and not _names_directory(parent, parent_fd):
            return None, "authority unreadable", ""
    finally:
        os.close(parent_fd)
    return record, problem, text


def _load_entry(parent_fd, leaf):
    try:
        fd = os.open(
            leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, "authority absent", ""
    except OSError:
        return None, "authority unreadable", ""
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, "authority unreadable", ""
            raw = handle.read({MAX_AUTHORITY_BYTES + 1})
    except OSError:
        return None, "authority unreadable", ""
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
