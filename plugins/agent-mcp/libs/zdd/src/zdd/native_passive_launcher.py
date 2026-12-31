"""Render the stable, POSIX-only entry for a retained native preparation."""

import shlex

_HANDLER = r'''
import json
import os
import re
import stat
import sys
from pathlib import Path


def directory(path, private=False):
    observed = path.lstat()
    if (path.resolve(strict=True) != path or observed.st_uid != os.getuid()
            or not stat.S_ISDIR(observed.st_mode) or observed.st_mode & (0o077 if private else 0o022)):
        raise ValueError
    return observed


def read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read(8193)
        if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_mode & 0o077 or len(raw) > 8192):
            raise ValueError
    return json.loads(raw)


def witness(record, expected=None):
    path = Path(record["executable"])
    entry, target = path.lstat(), path.stat()
    if (not path.is_absolute() or path.parent.resolve(strict=True) != path.parent
            or entry.st_uid not in (0, os.getuid()) or target.st_uid not in (0, os.getuid())
            or not stat.S_ISREG(target.st_mode) or target.st_mode & 0o022
            or not os.access(path, os.X_OK) or (expected is not None and path != expected)):
        raise ValueError
    if record["identity"] != [
        entry.st_dev, entry.st_ino, entry.st_mtime_ns, entry.st_size,
        target.st_dev, target.st_ino, target.st_mtime_ns, target.st_size,
    ]:
        raise ValueError
    return path


def run():
    mode, location, command, application, environment, verb = sys.argv[1:]
    root = Path(location)
    directory(root)
    if mode == "contract":
        print(json.dumps({
            "schema": "zdd.native-passive-launcher", "version": 1,
            "root": str(root), "service": application, "verb": verb,
        }))
        return
    if Path.cwd() != root:
        raise ValueError
    stage = root / ".native-passive"
    original = directory(stage, private=True)
    request = read(stage / "request.json")
    if (type(request["version"]) is not int or request["version"] != 3
            or request["root"] != str(root) or not re.fullmatch(r"[a-f0-9]{32}", request["id"])
            or not re.fullmatch(re.escape(application) + r"(?:-[a-f0-9]{12})?\.service", request["unit"])
            or read(stage / "dispatch.json") != {"id": request["id"]}):
        raise ValueError
    witness(request["launcher"], Path(os.path.abspath(command)))
    python = witness(request["runtime"])
    parent = python.parent.parent
    slot = parent.parent if parent.name == ".venv" else parent
    if (slot.parent != root / "versions" or python.parent.name != "bin"
            or python.name not in ("python", "python3")
            or not os.path.samestat(directory(stage, private=True), original)):
        raise ValueError
    os.environ[environment] = str(root)
    module = application.replace("-", "_") + ".native_passive_start"
    os.execv(python, [str(python), "-I", "-B", "-m", module, "--retained"])


try:
    run()
except (OSError, ValueError, KeyError, TypeError):
    print(json.dumps({
        "schema": "zdd.native-passive-result", "version": 1, "ready": False,
        "state": "preparation-unconfirmed", "reason": "retained-launcher-evidence-unavailable",
        "next_action": "inspect-selected-unit-and-retained-request",
    }), file=sys.stderr)
    raise SystemExit(78) from None
'''


def render(name: str, environment: str, stage: str) -> str:
    verb = {"agent-bridge": "start", "agent-dispatch": "serve"}[name]
    handler = shlex.quote(_HANDLER)
    invoke = f'/usr/bin/python3 -I -S -B -c {handler}'
    args = f'"$root" "$0" {shlex.quote(name)} {shlex.quote(environment)} {verb}'
    return (
        f'# zdd-native-passive-launcher:v1 {stage}\n'
        'native_passive_mode=\n'
        'if [ "$#" -eq 1 ] && [ "$1" = "--native-passive-launcher-contract" ]; then\n'
        '    native_passive_mode=contract\n'
        f'elif [ "${{1-}}" = {verb} ] && [ -n "${{INVOCATION_ID-}}" ]; then\n'
        '    native_cwd=$(pwd -P) || exit 78\n'
        '    if [ -e "$native_cwd/.native-passive" ] || [ -L "$native_cwd/.native-passive" ]; then\n'
        '        root=$native_cwd\n'
        '        native_passive_mode=retained\n'
        '    elif [ -e "$root/.native-passive" ] || [ -L "$root/.native-passive" ]; then\n'
        '        native_passive_mode=retained\n'
        '    fi\n'
        'fi\n'
        f'if [ -n "$native_passive_mode" ]; then exec {invoke} "$native_passive_mode" {args}; fi\n'
    )
