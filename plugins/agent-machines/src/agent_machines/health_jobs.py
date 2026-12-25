"""Read-only native job preparation; registration has a separate effect owner."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal, TypedDict
from xml.etree import ElementTree as ET

SCHEMA = "agent-machines.health.job-preparation"
NAME = "agent-machines-health"
ENROLLMENT_STATE = "agent-machines.health.enrollment.json"
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class JobPreparation(TypedDict):
    schema: str
    version: int
    status: str
    platform: str
    artifacts: dict[str, str]
    registered: bool
    enabled: bool
    qualification: str
    carrier_publication: str


class LinuxDefinition(TypedDict):
    schema: str
    version: Literal[1]
    platform: Literal["linux"]
    owner: str
    account_uid: int
    enabled: bool
    artifacts: dict[str, str]


class JobError(ValueError):
    """Bounded public preparation refusal, without private path details."""


def _text(value: str) -> str:
    if not value or any(ord(char) < 32 for char in value):
        raise JobError("invalid-job-path")
    return value


def _systemd(value: str, *, executable: bool = False) -> str:
    value = _text(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (value if executable else value.replace("$", "$$")) + '"'


def _systemd_directory(value: str) -> str:
    if _text(value) != value.strip() or value.endswith("\\"):
        raise JobError("invalid-job-path")
    return value.replace("%", "%%")


def _windows_health_xml_logon_type() -> str:
    """Resolve XML LogonType without sibling imports (health_jobs loads standalone).

    Defaults to ``InteractiveToken`` only when the per-machine policy file is
    absent. Rejects symlinked, unreadable, oversized, or malformed policy files
    fail-closed so invalid config never silently downgrades an S4U task.
    """
    override = os.environ.get("COPILOT_EXTENSIONS_WINDOWS_TASK_POLICY", "").strip()
    target = (
        Path(override)
        if override
        else Path.home() / ".copilot-extensions" / "windows-task-policy.json"
    )
    if target.is_symlink() or target.parent.is_symlink():
        raise JobError("invalid-windows-task-policy")
    if not target.exists():
        return "InteractiveToken"
    if not target.is_file():
        raise JobError("invalid-windows-task-policy")
    try:
        if target.stat().st_size > 16384:
            raise JobError("invalid-windows-task-policy")
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise JobError("invalid-windows-task-policy") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != "copilot-extensions.windows-task-policy"
        or type(raw.get("version")) is not int
        or raw.get("version") != 1
        or set(raw.keys()) - {"schema", "version", "logon_type"}
    ):
        raise JobError("invalid-windows-task-policy")
    value = raw.get("logon_type")
    if not isinstance(value, str):
        raise JobError("invalid-windows-task-policy")
    normalized = value.strip().lower()
    if normalized == "s4u":
        return "S4U"
    if normalized == "interactive":
        return "InteractiveToken"
    raise JobError("invalid-windows-task-policy")


def prepare(
    *, platform: str, payload: str, store: str, policy_token: str,
    user_id: str = "", windows_root: str = "", gui_python: str = "", runtime_site: str = "",
    logon_type: str | None = None,
) -> JobPreparation:
    """Render inert definitions for explicit review, never touch a scheduler."""
    if re.fullmatch(r"[a-f0-9]{64}", policy_token) is None:
        raise JobError("policy-token-required")
    if platform not in {"win32", "linux"}:
        raise JobError("native-health-job-unsupported")
    path_type = PureWindowsPath if platform == "win32" else PurePosixPath
    if not all(path_type(_text(value)).is_absolute() for value in (payload, store)):
        raise JobError("absolute-job-path-required")
    if any(".." in path_type(value).parts for value in (payload, store)):
        raise JobError("invalid-job-path")
    arguments = ["health", "run", "--store-dir", store, "--apply", "--expect-policy", policy_token]
    if platform == "win32":
        if (
            re.fullmatch(r"S-1-(?:5-21|12-1)(?:-[0-9]+){4}", user_id) is None
            or not PureWindowsPath(_text(windows_root)).is_absolute()
        ):
            raise JobError("interactive-user-and-windows-root-required")
        if not all(
            PureWindowsPath(_text(value)).is_absolute()
            and ".." not in PureWindowsPath(value).parts
            for value in (gui_python, runtime_site)
        ):
            raise JobError("windowless-runtime-required")
        system = PureWindowsPath(windows_root) / "System32"
        host = str(system / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        entry = str(PureWindowsPath(payload) / "scripts" / "health-job-entry.py")
        ET.register_namespace("", NS)
        task = ET.Element(f"{{{NS}}}Task", version="1.4")

        def element(
            parent: ET.Element, name: str, text: str | None = None, **attributes: str,
        ) -> ET.Element:
            node = ET.SubElement(parent, f"{{{NS}}}{name}", attributes)
            node.text = text
            return node

        trigger = element(element(task, "Triggers"), "TimeTrigger")
        repetition = element(trigger, "Repetition")
        element(repetition, "Interval", "PT1H")
        element(repetition, "StopAtDurationEnd", "false")
        element(trigger, "StartBoundary", "2000-01-01T00:00:15Z")
        element(trigger, "Enabled", "false")
        if logon_type is not None:
            if logon_type not in ("InteractiveToken", "S4U"):
                raise JobError("invalid-windows-task-policy")
            xml_logon = logon_type
        else:
            xml_logon = _windows_health_xml_logon_type()
        principal = element(element(task, "Principals"), "Principal", id="Author")
        element(principal, "UserId", user_id)
        element(principal, "LogonType", xml_logon)
        element(principal, "RunLevel", "LeastPrivilege")
        settings = element(task, "Settings")
        for key, value in (
            ("MultipleInstancesPolicy", "IgnoreNew"),
            ("DisallowStartIfOnBatteries", "false"), ("StopIfGoingOnBatteries", "false"),
            ("StartWhenAvailable", "true"), ("RunOnlyIfNetworkAvailable", "false"),
            ("Enabled", "false"), ("WakeToRun", "false"), ("ExecutionTimeLimit", "PT1M"),
        ):
            element(settings, key, value)
        action = element(element(task, "Actions", Context="Author"), "Exec")
        element(action, "Command", gui_python)
        element(action, "Arguments", subprocess.list2cmdline([
            "-I", "-B", "-X", "utf8", entry, "--site", runtime_site,
            "--powershell", host, "--payload", payload, "--store", store,
            "--expect-policy", policy_token,
        ]))
        element(action, "WorkingDirectory", payload)
        artifacts = {f"{NAME}.xml": ET.tostring(task, encoding="unicode")}
    else:
        if user_id or windows_root or gui_python or runtime_site:
            raise JobError("platform-job-options-mismatch")
        launcher = str(PurePosixPath(payload) / "bin" / "agent-machines")
        command = " ".join(_systemd(value) for value in ["/bin/bash", launcher, *arguments])
        artifacts = {
            f"{NAME}.service": (
                "[Unit]\nDescription=Bounded local machine health collection\n\n"
                "[Service]\nType=oneshot\n"
                f"ExecStart={command}\nWorkingDirectory={_systemd_directory(payload)}\n"
                "TimeoutStartSec=55s\nTimeoutStopSec=5s\nKillMode=control-group\n"
                "Restart=no\n"
            ),
            f"{NAME}.timer": (
                "[Unit]\nDescription=Hourly local machine health collection\n\n"
                "[Timer]\nOnCalendar=*-*-* *:00:15 UTC\nPersistent=true\n"
                "AccuracySec=1s\nRandomizedDelaySec=0\n"
                f"Unit={NAME}.service\n\n[Install]\nWantedBy=timers.target\n"
            ),
        }
    return {
        "schema": SCHEMA, "version": 1, "status": "prepared",
        "platform": platform, "artifacts": artifacts, "registered": False, "enabled": False,
        "qualification": "native-scheduler-not-qualified", "carrier_publication": "not-requested",
    }


def installed_definition(
    *, slot: str, python: str, gui_python: str, identity: str, store: str,
    policy_token: str, user_id: str, windows_root: str, owner: str, enabled: bool,
    logon_type: str | None = None,
) -> str:
    """Render only an installation-selected closure, never a configurable action."""
    if re.fullmatch(r"[a-f0-9]{32}:[a-f0-9]{64}", identity) is None:
        raise JobError("installed-build-identity-required")
    if re.fullmatch(r"urn:copilot-extensions:health-job:[a-f0-9]{64}", owner) is None:
        raise JobError("installed-job-owner-required")
    directory = PureWindowsPath(slot)
    if not directory.is_absolute() or directory.parent.name != "versions" or directory.name == "dev":
        raise JobError("immutable-job-runtime-required")
    prepared = prepare(
        platform="win32", payload=slot, store=store, policy_token=policy_token,
        user_id=user_id, windows_root=windows_root, gui_python=gui_python,
        runtime_site=str(PureWindowsPath(python).parent.parent / "Lib" / "site-packages"),
        logon_type=logon_type,
    )
    root = ET.fromstring(prepared["artifacts"][f"{NAME}.xml"])
    info = ET.Element(f"{{{NS}}}RegistrationInfo")
    ET.SubElement(info, f"{{{NS}}}Description").text = owner
    root.insert(0, info)
    ET.SubElement(_required(root, f"{{{NS}}}Settings"), f"{{{NS}}}UseUnifiedSchedulingEngine").text = "true"
    action = _required(root, f"{{{NS}}}Actions/{{{NS}}}Exec")
    _required(action, f"{{{NS}}}Arguments").text = subprocess.list2cmdline([
        "-I", "-S", "-B", "-X", "utf8", str(directory / ".runtime-bootstrap" / "runtime_launcher.py"),
        "--gui-runtime", "--runtime-identity", identity, "-m", "agent_machines.health_job",
        "--store", store, "--expect-policy", policy_token,
    ])
    _required(root, f"{{{NS}}}Triggers/{{{NS}}}TimeTrigger/{{{NS}}}Enabled").text = "true"
    _required(root, f"{{{NS}}}Settings/{{{NS}}}Enabled").text = "true" if enabled else "false"
    return ET.tostring(root, encoding="unicode")


def _required(root: ET.Element, path: str) -> ET.Element:
    node = root.find(path)
    if node is None:
        raise JobError("invalid-native-job-definition")
    return node


def installed_linux_definition(
    *, slot: str, python: str, identity: str, store: str,
    policy_token: str, owner: str, account_uid: int, enabled: bool,
) -> LinuxDefinition:
    """Render a retained finite action, not the replaceable payload launcher."""
    if re.fullmatch(r"[a-f0-9]{32}:[a-f0-9]{64}", identity) is None:
        raise JobError("installed-build-identity-required")
    if re.fullmatch(r"urn:copilot-extensions:health-job:[a-f0-9]{64}", owner) is None:
        raise JobError("installed-job-owner-required")
    directory, interpreter = PurePosixPath(_text(slot)), PurePosixPath(_text(python))
    if (
        not directory.is_absolute() or directory.parent.name != "versions"
        or directory.name in {"", ".", "..", "dev"} or ".." in directory.parts
        or interpreter.parent not in {directory / "bin", directory / ".venv" / "bin"}
        or interpreter.name != "python"
    ):
        raise JobError("immutable-job-runtime-required")
    if type(account_uid) is not int or account_uid < 0 or type(enabled) is not bool:
        raise JobError("invalid-local-job-account")
    if (
        not PurePosixPath(_text(store)).is_absolute() or ".." in PurePosixPath(store).parts
        or re.fullmatch(r"[a-f0-9]{64}", policy_token) is None
    ):
        raise JobError("invalid-local-job-enrollment")
    name = "ce-health-" + owner.rsplit(":", 1)[1][:32]
    arguments = [
        "-I", "-S", "-B", "-X", "utf8",
        str(directory / ".runtime-bootstrap" / "runtime_launcher.py"),
        "--runtime-identity", identity, "-m", "agent_machines.health_job",
        "--store", store, "--expect-policy", policy_token,
    ]
    command = " ".join([_systemd(python, executable=True), *(_systemd(value) for value in arguments)])
    return {
        "schema": "agent-machines.health.linux-definition", "version": 1,
        "platform": "linux", "owner": owner, "account_uid": account_uid, "enabled": enabled,
        "artifacts": {
            f"{name}.service": (
                f"[Unit]\nDescription={owner}\n\n[Service]\nType=oneshot\n"
                f"ExecStart={command}\nWorkingDirectory={_systemd_directory(slot)}\n"
                "TimeoutStartSec=55s\nTimeoutStopSec=5s\nKillMode=control-group\nRestart=no\n"
            ),
            f"{name}.timer": (
                f"[Unit]\nDescription={owner}\n\n[Timer]\n"
                "OnCalendar=*-*-* *:00:15 UTC\nPersistent=true\n"
                "AccuracySec=1s\nRandomizedDelaySec=0\n"
                f"Unit={name}.service\n\n[Install]\nWantedBy=timers.target\n"
            ),
        },
    }
