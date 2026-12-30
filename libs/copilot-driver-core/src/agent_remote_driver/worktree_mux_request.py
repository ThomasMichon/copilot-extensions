"""Wire shape for submitting one detached Windows worktree mux launch."""

import re
from pathlib import PureWindowsPath
from typing import Any


KIND = "windows-worktree-mux-create-v1"
MAX_WORKTREE_ID = 200
_WORKTREE_SESSION = re.compile(rf"wt-[A-Za-z0-9_-]{{1,{MAX_WORKTREE_ID}}}")


def session_name_limit(session: str) -> int:
    return MAX_WORKTREE_ID + len("wt-") if _WORKTREE_SESSION.fullmatch(session) else 200


def _literal_path(token: str) -> PureWindowsPath:
    if re.fullmatch(r"'(?:[^']|'')+'", token) is None:
        raise ValueError("Worktree launch path must be a quoted literal")
    path = PureWindowsPath(token[1:-1].replace("''", "'"))
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Worktree launch path must be absolute")
    return path


def parse(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """Keep arbitrary mux operations and transport-only variables off the launch lane."""
    if set(payload) != {"session", "argv"}:
        raise ValueError("Invalid worktree mux request")
    session, argv = payload["session"], payload["argv"]
    if (
        not isinstance(session, str) or _WORKTREE_SESSION.fullmatch(session) is None
        or not isinstance(argv, list) or not 7 <= len(argv) <= 512
        or any(not isinstance(part, str) or "\0" in part for part in argv)
        or sum(map(len, argv)) > 30000
        or argv[:4] != ["new-session", "-d", "-s", session]
    ):
        raise ValueError("Invalid detached worktree mux command")
    i = 4
    if argv[i:i + 3] == ["-P", "-F", "#{pane_id}"]:
        i += 3
    if len(argv) < i + 3 or argv[i] != "-c" or not PureWindowsPath(argv[i + 1]).is_absolute():
        raise ValueError("Worktree mux launch requires an absolute pane directory")
    i += 2
    while argv[i:i + 1] == ["-e"]:
        if i + 1 >= len(argv):
            raise ValueError("Missing worktree pane environment entry")
        name, sep, _ = argv[i + 1].partition("=")
        if (
            not sep or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None
            or name.upper() in {"SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY"}
        ):
            raise ValueError("Invalid worktree pane environment entry")
        i += 2
    pane = argv[i:]
    if (
        len(pane) not in {7, 9}
        or pane[:4] != ["pwsh.exe", "-NoProfile", "-NoLogo", "-File"]
        or pane[-2] != "-Manifest"
    ):
        raise ValueError("Worktree mux launch requires the admitted pane launcher")
    launcher, manifest = _literal_path(pane[4]), _literal_path(pane[-1])
    if (
        launcher.name.lower() != "pane-launch.ps1"
        or manifest.parent.name.lower() != "pane-args"
        or re.fullmatch(r"aw-pane-[a-z0-9_]{8,32}\.json", manifest.name) is None
        or len(pane) == 9 and (
            pane[5] != "-Receipt" or _literal_path(pane[6]) !=
            manifest.with_name(manifest.name + ".receipt.json")
        )
    ):
        raise ValueError("Invalid Worktrees pane launch handoff")
    return session, argv
