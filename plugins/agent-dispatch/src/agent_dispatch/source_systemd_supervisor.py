"""The selected Dispatch application's classic named systemd supervisor."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import stat
import sys
from contextlib import redirect_stderr
from pathlib import Path

COMMAND = "__source-systemd-supervisor"
_PROFILE = re.compile(r"[A-Za-z0-9_-]+")
_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
_MAX_PROFILE = 64 * 1024


def _held(root: Path) -> bool:
    suite = root.parent.parent
    markers = (suite / "maintenance", suite / "footprint-migration" / "fence", root / "maintenance")
    if any(os.path.lexists(marker) for marker in markers):
        return True
    notice = suite / "maintenance.json"
    try:
        info = notice.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_PROFILE:
            return True
        with notice.open("rb") as stream:
            raw = stream.read(_MAX_PROFILE + 1)
        data = json.loads(raw) if len(raw) <= _MAX_PROFILE else None
    except FileNotFoundError:
        return any(os.path.lexists(marker) for marker in markers)
    except (OSError, ValueError):
        return True
    return not (
        isinstance(data, dict) and type(data.get("version")) is int and data["version"] == 1
        and data.get("status") == "complete"
        and all(isinstance(data.get(key), str) and data[key].strip() for key in (
            "ownerSessionId", "startedAt", "summary",
        ))
    ) or any(os.path.lexists(marker) for marker in markers)


def _scoped_names(root: Path, name: str) -> tuple[str, str]:
    # Match the POSIX installer's case-folding and root-scoped service names.
    scope = hashlib.sha256(str(root).lower().encode("ascii")).hexdigest()[:12]
    return f"agent-dispatch-{scope}.service", f"agent-dispatch-supervisor-{scope}-{name}.service"


def render(home: Path, root: Path, name: str) -> str:
    if (
        root != home / ".copilot-extensions" / "apps" / "agent-dispatch"
        or _PATH.fullmatch(str(root)) is None or _PROFILE.fullmatch(name) is None
    ):
        raise ValueError("unsupported native supervisor root or profile name")
    coordinator, unit = _scoped_names(root, name)
    search = (
        f"{home}/.local/bin:{home}/.bun/bin:"
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    )
    return (
        "# agent-dispatch Source named supervisor v1\n"
        "[Unit]\n"
        "Description=agent-dispatch -- named embody supervisor\n"
        f"After=network.target {coordinator}\n"
        "StartLimitIntervalSec=120\nStartLimitBurst=5\n\n"
        "[Service]\nType=simple\n"
        f"Environment=PATH={search}\nEnvironment=AGENT_DISPATCH_INSTALL_DIR={root}\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={home}/.local/bin/agent-dispatch {COMMAND} run {name}\n"
        "Restart=on-failure\nRestartSec=10\nRestartPreventExitStatus=78\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _read_profile(path: Path) -> tuple[dict[str, str], str]:
    from .registrar_discovery import _parse_env_file

    info = path.lstat()
    getuid = getattr(os, "getuid", None)
    if (
        not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_PROFILE
        or getuid is None or path.resolve(strict=True) != path or info.st_uid != getuid()
    ):
        raise ValueError("native supervisor profile is not an ordinary owned file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_PROFILE + 1)
    if len(data) > _MAX_PROFILE:
        raise ValueError("native supervisor profile exceeds the read budget")
    text = data.decode("utf-8")
    if any(line.rstrip().endswith("\\") for line in text.splitlines()):
        raise ValueError("native supervisor profile uses unsupported continuations")
    values = _parse_env_file(path, strict=True, content=data)
    for key, value in values.items():
        # Don't approximate systemd's multiline and escaped-quote grammar.
        if len(value) >= 2 and value.startswith(("'", '"')) and value.endswith(value[0]):
            value = value[1:-1]
        if any(char in value for char in ("'", '"', "\\", "\0")):
            raise ValueError("native supervisor profile uses unsupported quoting")
        values[key] = value
    return values, hashlib.sha256(data).hexdigest()


def _named_lane(
    root: Path, name: str,
) -> tuple[Path, dict[str, str], str, list[str], argparse.Namespace]:
    from .supervise_registration_cli import build_profile_parser
    from .supervisor_lane_status import profile_arguments

    primary = root / "supervisor.env"
    if os.path.lexists(primary):
        values, _digest = _read_profile(primary)
        if values.get("AGENT_DISPATCH_SUPERVISE_MODE", "").lower() == "serve":
            raise ValueError("a master supervisor has custody of named profiles")
    path = root / "supervisors" / f"{name}.env"
    values, digest = _read_profile(path)
    if values.get("AGENT_DISPATCH_SUPERVISE_MODE", "").lower() not in ("", "legacy"):
        raise ValueError("only classic named supervisor profiles are supported")
    arguments = profile_arguments(values)
    try:
        with redirect_stderr(io.StringIO()):
            parsed = build_profile_parser().parse_args(arguments)
    except SystemExit as error:
        raise ValueError("invalid classic supervisor arguments") from error
    if (
        not parsed.label or getattr(parsed, "supervise_command", None) or parsed.once
        or getattr(parsed, "no_single_instance", False)
        or not math.isfinite(parsed.interval) or parsed.interval <= 0
    ):
        raise ValueError("named profile must select a label-gated resident lane")
    return path, values, digest, arguments, parsed


def command(argv: list[str]) -> int:
    from .action_controls import action_decision
    from .install_paths import (
        _selector_is_new,
        capture_service_environment,
        capture_supervisor_environment,
        coordinator_config_identity,
        temporary_environment,
    )
    from .source_start import config_identity, require_selected_source

    parser = argparse.ArgumentParser(prog=f"agent-dispatch {COMMAND}", allow_abbrev=False)
    parser.add_argument("action", choices=("render", "run"))
    parser.add_argument("profile")
    args = parser.parse_args(argv)
    try:
        root = require_selected_source()
        unit = render(Path.home(), root, args.profile)
        if sys.platform != "linux" or not _selector_is_new(root.parent.parent):
            raise ValueError("named systemd supervisor requires the selected Linux application")
        if args.action == "run" and _held(root):
            return 78
        path, values, digest, arguments, parsed = _named_lane(root, args.profile)
        if args.action == "render":
            print(unit, end="")
            return 0
        decision = action_decision("automatic-runtime-reconcile", root=root, automatic=True)
        if decision.inhibited or decision.error:
            return 78
        from .config import load_config
        from .supervisor_lane_status import (
            GENERATION_ENV,
            PROFILE_ENV,
            RESTART_NATIVE_LANE,
            LaneSuperseded,
        )
        from .supervisor_native_lifecycle import native_restart_unit

        service = capture_service_environment(root)
        identity = coordinator_config_identity(
            root, load_config_fn=load_config, config_identity_fn=config_identity, captured=service,
        )
        _, name = _scoped_names(root, args.profile)
        effective = capture_supervisor_environment(
            root, profile_values=values, profile_name=str(path), service_env=service,
            coordinator_identity=identity, expand_profile_values=False,
        )
        effective.update({
            PROFILE_ENV: str(path), GENERATION_ENV: digest,
            "AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT": name,
            "AGENT_DISPATCH_SUPERVISOR_MAIN_PID": str(os.getpid()),
        })
        if not _selector_is_new(root.parent.parent) or _held(root):
            return 78
        with temporary_environment(effective):
            if native_restart_unit() != name:
                return 78
    except (OSError, ValueError, RuntimeError):
        # Profile data and the effective environment are not diagnostic output.
        print("agent-dispatch: named systemd supervisor could not be qualified", file=sys.stderr)
        return 78
    sys.argv[1:] = arguments
    native = RESTART_NATIVE_LANE.set(True)
    try:
        with temporary_environment(effective):
            return int(parsed.func(parsed))
    except LaneSuperseded:
        return 75
    finally:
        RESTART_NATIVE_LANE.reset(native)
