"""Frozen recognition of Manager's application layout, without loading its code."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex

from .automatic_update_ownership import _unique_object

# Root-bound global renderings from runtime_application_binstubs.global_binstubs.
# Normalize only the one literal root binding, not any other launcher behavior.
# Newest first; an older rendering stays recognized until its owner republishes.
_SELECTION_DIGESTS = {
    "posix": (
        "840c1abdd72039944a0c5ed71dde854b5cab05a1596f0d9ca87da291f4a8b527",
        "0056def123305af4e93015d938cb7641f43d4a01bd59aacf8620071969d3b259",
    ),
    "nt": (
        "fbf961143a76adb194b060d6c3a77913a137b7f5dcb1de10512d8adb02cc9e29",
        "5997499f2b7dd953af91c1c601ee97620174295b494218a213ccbcb74f93e104",
    ),
}


def recognized_launcher(content: bytes, root: Path, *, platform: str) -> bool:
    """Recognize the published standard-root selector, never render or execute it."""
    literal = str(root)
    if platform == "posix":
        binding = '[ -n "$root" ] || root=' + shlex.quote(literal) + "\n"
    elif platform == "nt":
        binding = (
            'if not defined WORKTREE_MANAGER_ROOT set "WORKTREE_MANAGER_ROOT='
            + literal.replace("%", "%%") + '"\r\n'
        )
    else:
        return False
    expected = binding.encode("utf-8")
    if content.count(expected) != 1:
        return False
    normalized = content.replace(expected, b"<manager-root>\n")
    return hashlib.sha256(normalized).hexdigest() in _SELECTION_DIGESTS[platform]


def validate_application(content: bytes, generation: str) -> str:
    """Require the known Manager identity and this completed construction."""
    record = json.loads(content, object_pairs_hook=_unique_object)
    if not isinstance(record, dict):
        raise ValueError("Manager application declaration must be an object")
    commands = record.get("commands")
    construction = record.get("construction")
    if (
        record.get("name") != "worktree-manager"
        or record.get("module") not in (
            "worktree_manager", "worktree_manager.__main__:console_entry",
        )
        or record.get("root_environment") != "WORKTREE_MANAGER_ROOT"
        or record.get("default_directory") != ".worktree-manager"
        or not isinstance(commands, list) or not commands
        or any(
            not isinstance(name, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
            for name in commands
        )
        or len(set(commands)) != len(commands) or "worktree-manager" not in commands
        or not isinstance(construction, dict)
        or construction.get("runtime_version") not in (
            generation, re.sub(r"[.+]repair\.[0-9a-f]{32}$", "", generation),
        )
        or not isinstance(construction.get("payload_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", construction["payload_hash"]) is None
    ):
        raise ValueError("Manager application declaration disagrees with its selection")
    return str(construction["payload_hash"])
