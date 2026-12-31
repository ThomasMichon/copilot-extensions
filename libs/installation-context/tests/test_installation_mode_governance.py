"""Tests for non-operative installation-mode governance."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol, TypedDict, cast

import pytest

if TYPE_CHECKING:
    import installation_context as _production
    from typing_extensions import Unpack


class _SourceVector(TypedDict):
    normalized: dict[str, str | None]
    marketplaceId: str
    sha256: str
    descriptor: dict[str, object]
    marketplaceKey: str


class _CellLayout(TypedDict):
    vector: _SourceVector
    marketplace_id: str
    durable: Path
    cell: Path
    plugin_root: Path
    payload: Path
    namespace: Path
    install: Path
    namespace_generation: int
    install_generation: int


class _Environment(TypedDict):
    platform: str
    homeRealPath: str
    wslDistro: str | None


class _EnvironmentArguments(TypedDict, total=False):
    durable_home: str | os.PathLike[str] | None
    environment: Mapping[str, str] | None
    os_profile: str | os.PathLike[str] | None
    platform: str | None
    wsl_distro: str | None


class _ResolveOptions(_EnvironmentArguments, total=False):
    legacy_probe: Mapping[str, object] | None
    policy_path: str | os.PathLike[str] | None
    payload_root: str | os.PathLike[str] | None
    plugin_id: str | None
    copilot_home: str | os.PathLike[str] | None
    project_root: str | os.PathLike[str] | None
    context: str | os.PathLike[str] | None
    expected_marketplace_id: str | None
    expected_plugin_id: str | None
    expected_payload_root: str | os.PathLike[str] | None
    expected_cell_root: str | os.PathLike[str] | None
    source_descriptor: Mapping[str, object] | None
    marketplace_key: str | None
    current_time: datetime | str | None
    host: str | None
    pid_is_live: Callable[[int], bool] | None


class _ResolveArguments(_ResolveOptions):
    legacy_root: str | os.PathLike[str]


class _OwnershipArguments(_EnvironmentArguments):
    context: str | os.PathLike[str]
    expected_marketplace_id: str
    expected_plugin_id: str
    legacy_root: str | os.PathLike[str]


class _AttributionArguments(_OwnershipArguments):
    legacy_items: Sequence[Mapping[str, object]]


class _LockedAttributionArguments(_AttributionArguments):
    legacy_lock: AbstractContextManager[object]


class _GenerationArguments(_OwnershipArguments):
    expected_namespace_generation: int
    expected_install_generation: int
    expected_activation_generation: int


class _DeactivationArguments(_GenerationArguments):
    legacy_probe: Mapping[str, object]
    expected_tombstone_activation_generation: int


class _LockedDeactivationArguments(_DeactivationArguments):
    legacy_lock: AbstractContextManager[object]


class _RetirementArguments(_GenerationArguments):
    retirement_id: str
    legacy_items: Sequence[Mapping[str, object]]
    health_report: Mapping[str, object]
    legacy_lock: AbstractContextManager[object]


class _GovernanceModule(Protocol):
    _is_wsl_guest: Callable[[], bool]

    @property
    def InstallationContextError(self) -> type[Exception]: ...

    @property
    def _DirectoryLock(self) -> type[_production._DirectoryLock]: ...

    @property
    def MalformedDeploymentManifest(self) -> type[_production.MalformedDeploymentManifest]: ...

    @property
    def RUNTIME_DEPLOYMENT_SCHEMA(self) -> str: ...

    @property
    def RUNTIME_DEPLOYMENT_FILE(self) -> str: ...

    def read_json(self, path: str | os.PathLike[str]) -> Any: ...

    def read_deployment_manifest(self, path: str | os.PathLike[str]) -> Any: ...

    def resolve_context(
        self, *, payload_root: str | os.PathLike[str] | None = None,
        plugin_id: str | None = None, copilot_home: str | os.PathLike[str] | None = None,
        project_root: str | os.PathLike[str] | None = None,
        durable_home: str | os.PathLike[str] | None = None,
        context: str | os.PathLike[str] | None = None,
        expected_marketplace_id: str | None = None, expected_plugin_id: str | None = None,
        expected_payload_root: str | os.PathLike[str] | None = None,
        expected_cell_root: str | os.PathLike[str] | None = None,
        source_descriptor: Mapping[str, object] | None = None,
        marketplace_key: str | None = None, environment: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...

    def _deployment_owner(
        self, resolution: Mapping[str, object], arguments: Mapping[str, object],
    ) -> dict[str, Any]: ...

    def resolve_runtime_deployment(
        self, **arguments: Unpack[_ResolveArguments],
    ) -> dict[str, Any]: ...

    def _current_environment(
        self, *, environment: Mapping[str, str],
        os_profile: str | os.PathLike[str] | None,
        platform: str | None, wsl_distro: str | None,
    ) -> tuple[dict[str, Any], Path]: ...

    def resolve_installation_mode(
        self, **arguments: Unpack[_ResolveArguments],
    ) -> dict[str, Any]: ...

    def probe_legacy_entrypoint(
        self, **arguments: Unpack[_ResolveArguments],
    ) -> dict[str, Any]: ...

    def enter_maintenance(
        self, *, scope: str, owner: str, reason: str,
        expected_duration_seconds: int, context: str | os.PathLike[str] | None = None,
        expected_marketplace_id: str | None = None,
        expected_plugin_id: str | None = None,
        **arguments: Unpack[_EnvironmentArguments],
    ) -> dict[str, Any]: ...

    def compare_and_swap_activation(
        self, *, context: str | os.PathLike[str], expected_marketplace_id: str,
        expected_plugin_id: str, expected_namespace_generation: int,
        expected_install_generation: int, expected_activation_generation: int,
        activation_mode: str, activation_state: str, legacy_disposition: str,
        legacy_probe: Mapping[str, object], legacy_root: str | os.PathLike[str] | None = None,
        maintenance_token: str | None = None,
        **arguments: Unpack[_EnvironmentArguments],
    ) -> dict[str, Any]: ...

    def attribute_legacy_state(
        self, *, legacy_lock: AbstractContextManager[object],
        maintenance_token: str | None = None,
        **arguments: Unpack[_AttributionArguments],
    ) -> dict[str, Any]: ...

    def deactivate_installation(
        self, *, legacy_probe: Mapping[str, object],
        expected_tombstone_activation_generation: int | None = None,
        expect_tombstone_absent: bool = False,
        legacy_lock: AbstractContextManager[object] | None = None,
        maintenance_token: str | None = None,
        **arguments: Unpack[_GenerationArguments],
    ) -> dict[str, Any]: ...

    def retire_legacy_compatibility(
        self, **arguments: Unpack[_RetirementArguments],
    ) -> dict[str, Any]: ...

    def recheck_loop_governance(
        self, *, baseline: Mapping[str, object] | None = None,
        **arguments: Unpack[_OwnershipArguments],
    ) -> dict[str, Any]: ...

    def _parse_rfc3339_utc(self, value: object, label: str) -> datetime: ...

    def _maintenance_inspection(
        self, *, profile: Path, plugin_root: Path | None,
        current_time: datetime, host: str, pid_is_live: Callable[[int], bool],
    ) -> dict[str, Any]: ...

    def probe_remote_maintenance(
        self, command: Sequence[str],
    ) -> dict[str, Any]: ...


if TYPE_CHECKING:
    _checked_module: _GovernanceModule = _production


LIB = Path(__file__).resolve().parents[1]
PYTHON_SCRIPT = LIB / "installation_context.py"
POSIX_SCRIPT = LIB / "installation-context.sh"
_REQUESTED_POWERSHELL = os.environ.get("INSTALLATION_CONTEXT_POWERSHELL")
if _REQUESTED_POWERSHELL:
    POWERSHELL = shutil.which(_REQUESTED_POWERSHELL)
    if POWERSHELL is None:
        raise RuntimeError(
            f"Requested installation-context PowerShell runner is unavailable: {_REQUESTED_POWERSHELL}"
        )
else:
    POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
SOURCE_FIXTURES = LIB / "fixtures" / "source-identities.json"
GOVERNANCE_FIXTURES = LIB / "fixtures" / "installation-mode-governance.json"
PLUGIN_ID = "agent-example"
ALL_RUNNERS = [
    "python",
    "posix",
    pytest.param(
        "powershell",
        marks=pytest.mark.skipif(
            POWERSHELL is None, reason="PowerShell is not installed"
        ),
    ),
]
EXHAUSTIVE_ADAPTERS = (
    os.environ.get("INSTALLATION_CONTEXT_EXHAUSTIVE_ADAPTERS") == "1"
)
REFERENCE_RUNNERS = (
    ALL_RUNNERS
    if EXHAUSTIVE_ADAPTERS
    else ["python"]
)


def _supported_bash() -> str | None:
    if os.name == "nt":
        return None
    candidate = shutil.which("bash")
    if candidate is None:
        return None
    try:
        result = subprocess.run(
            [
                candidate,
                "--noprofile",
                "--norc",
                "-c",
                "((BASH_VERSINFO[0] > 4 || "
                "(BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4)))",
            ],
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return candidate if result.returncode == 0 else None


BASH = _supported_bash()


def _load_module(*, native_environment: bool = False) -> _GovernanceModule:
    spec = importlib.util.spec_from_file_location("installation_context", PYTHON_SCRIPT)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    spec.loader.exec_module(loaded)
    module = cast(_GovernanceModule, loaded)
    if not native_environment:
        # In-process API fixtures describe isolated non-guest profiles.
        # Native subprocess parity uses the unchanged SDK and real observation.
        module._is_wsl_guest = lambda: False
    return module


@pytest.mark.installation_context_smoke
def test_explicit_powershell_unavailable_fails_instead_of_skipping() -> None:
    environment = {**os.environ}
    environment["INSTALLATION_CONTEXT_POWERSHELL"] = "installation-context-shell-does-not-exist"
    result = subprocess.run(
        [sys.executable, "-c", "import runpy,sys; runpy.run_path(sys.argv[1])", __file__],
        env=environment, capture_output=True, text=True, check=False, timeout=20,
    )
    assert result.returncode != 0
    assert "Requested installation-context PowerShell runner is unavailable" in result.stderr


def _source_vector(index: int = 0) -> _SourceVector:
    return cast(
        _SourceVector,
        json.loads(SOURCE_FIXTURES.read_text(encoding="utf-8"))["vectors"][index],
    )


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _environment() -> _Environment:
    if sys.platform == "win32":
        profile = Path(os.environ["USERPROFILE"]).resolve()
        platform = "windows"
    else:
        import pwd

        profile = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        platform = "posix"
    module = _load_module(native_environment=True)
    current, _profile = module._current_environment(
        environment=os.environ, os_profile=profile, platform=platform, wsl_distro=None,
    )
    return cast(_Environment, current)


def _api_environment(profile: Path) -> _Environment:
    return {
        "platform": "posix",
        "homeRealPath": str(profile.resolve()),
        "wslDistro": None,
    }


def _profile_environment(profile: Path) -> _Environment:
    return {
        "platform": "windows" if os.name == "nt" else "posix",
        "homeRealPath": str(profile.resolve()),
        "wslDistro": None,
    }


def _cell_layout(
    tmp_path: Path,
    *,
    vector_index: int = 0,
    namespace_generation: int = 1,
    install_generation: int = 2,
) -> _CellLayout:
    vector = _source_vector(vector_index)
    normalized = vector["normalized"]
    assert isinstance(normalized, dict)
    marketplace_id = str(vector["marketplaceId"])
    durable = tmp_path / "durable"
    cell = durable / "marketplaces" / marketplace_id
    plugin_root = cell / "plugins" / PLUGIN_ID
    payload = tmp_path / f"payload-{vector_index}"
    payload.mkdir(parents=True)
    namespace = cell / "namespace.json"
    install = plugin_root / "install.json"
    _write_json(
        namespace,
        {
            "schema": "copilot-extensions.marketplace-namespace",
            "version": 1,
            "marketplaceId": marketplace_id,
            "source": {
                "kind": normalized["kind"],
                "canonical": normalized["canonical"],
                "ref": normalized["ref"],
                "fingerprint": f"sha256:{vector['sha256']}",
            },
            "locators": [],
            "generation": namespace_generation,
            "state": "active",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        },
    )
    _write_json(
        install,
        {
            "schema": "copilot-extensions.plugin-installation",
            "version": 1,
            "marketplaceId": marketplace_id,
            "pluginId": PLUGIN_ID,
            "pluginRoot": str(plugin_root.resolve()),
            "namespaceReceipt": str(namespace.resolve()),
            "payload": {
                "root": str(payload.resolve()),
                "version": "1.0.0",
                "origin": "explicit",
            },
            "roots": {
                "versions": "versions",
                "snapshots": "snapshots",
                "state": "state",
                "run": "run",
                "logs": "logs",
                "cache": "cache",
                "launchers": "launchers",
            },
            "generation": install_generation,
            "state": "active",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        },
    )
    return {
        "vector": vector,
        "marketplace_id": marketplace_id,
        "durable": durable,
        "cell": cell,
        "plugin_root": plugin_root,
        "payload": payload,
        "namespace": namespace,
        "install": install,
        "namespace_generation": namespace_generation,
        "install_generation": install_generation,
    }


def _activation(
    layout: _CellLayout,
    *,
    mode: str = "namespaced",
    state: str = "active",
    environment: Mapping[str, object] | None = None,
    namespace_generation: int | None = None,
    install_generation: int | None = None,
    generation: int = 3,
) -> Path:
    plugin_root = Path(layout["plugin_root"])
    activation = plugin_root / "installation-activation.json"
    _write_json(
        activation,
        {
            "schema": "copilot-extensions.installation-activation",
            "version": 1,
            "marketplaceId": layout["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "mode": mode,
            "state": state,
            "environment": environment or _environment(),
            "context": str(Path(layout["install"]).resolve()),
            "namespaceGeneration": (
                layout["namespace_generation"]
                if namespace_generation is None
                else namespace_generation
            ),
            "installGeneration": (
                layout["install_generation"]
                if install_generation is None
                else install_generation
            ),
            "generation": generation,
            "legacy": {
                "disposition": "absent" if mode == "namespaced" else "restored",
                "probe": {
                    "declared": True,
                    "result": "absent",
                    "checkedAt": "2026-01-01T00:00:00Z",
                },
            },
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        },
    )
    return activation


def _legacy_items(profile: Path) -> list[dict[str, str]]:
    return [
        {
            "kind": "path",
            "identity": f".{PLUGIN_ID}",
            "path": str((profile / f".{PLUGIN_ID}").resolve()),
        },
        {
            "kind": "path",
            "identity": f".local/bin/{PLUGIN_ID}",
            "path": str((profile / ".local" / "bin" / PLUGIN_ID).resolve()),
        },
    ]


def _retirement_health(*, status: str = "ready", reason: str = "cell-runtime-healthy") -> dict[str, object]:
    return {
        "kind": "example-runtime",
        "status": status,
        "reason": reason,
        "checkedAt": "2026-01-01T00:15:00Z",
        "evidence": {"source": "test"},
    }


def _policy(
    enabled: bool, marketplace_id: str, *, plugin_enabled: bool | None = None,
) -> dict[str, object]:
    marketplace: dict[str, object] = {"enabled": enabled}
    if plugin_enabled is not None:
        marketplace["plugins"] = {PLUGIN_ID: {"enabled": plugin_enabled}}
    return {
        "schema": "copilot-extensions.installation-mode",
        "version": 1,
        "installationMode": {
            "enabled": not enabled,
            "marketplaces": {marketplace_id: marketplace},
        },
    }


def _api_arguments(
    layout: _CellLayout,
    profile: Path,
    legacy: Path,
    **overrides: Unpack[_ResolveOptions],
) -> _ResolveArguments:
    arguments: _ResolveArguments = {
        "payload_root": layout["payload"],
        "plugin_id": PLUGIN_ID,
        "durable_home": layout["durable"],
        "legacy_root": legacy,
        "source_descriptor": layout["vector"]["descriptor"],
        "marketplace_key": layout["vector"]["marketplaceKey"],
        "os_profile": profile,
        "platform": "posix",
        "wsl_distro": None,
        "current_time": "2026-01-01T00:30:00Z",
        "host": "test-host.example",
        "pid_is_live": lambda pid: pid == 1234,
        "environment": {},
    }
    return {**arguments, **overrides}


def _cli_arguments(
    layout: _CellLayout,
    legacy: Path,
    *,
    action: str,
    probe: dict[str, object] | None = None,
    policy_path: Path | None = None,
) -> list[str]:
    arguments = [
        action,
        "--payload-root",
        str(layout["payload"]),
        "--plugin-id",
        PLUGIN_ID,
        "--source-json",
        json.dumps(layout["vector"]["descriptor"], separators=(",", ":")),
        "--marketplace-key",
        str(layout["vector"]["marketplaceKey"]),
        "--durable-home",
        str(layout["durable"]),
        "--legacy-root",
        str(legacy),
    ]
    if probe is not None:
        arguments.extend(
            [
                "--legacy-probe-json",
                json.dumps(probe, separators=(",", ":")),
            ]
        )
    if policy_path is not None:
        arguments.extend(["--policy-path", str(policy_path)])
    return arguments


def _activation_cas_arguments(
    layout: _CellLayout,
    legacy: Path,
    *,
    expected_marketplace_id: str | None = None,
    expected_plugin_id: str = PLUGIN_ID,
    expected_namespace_generation: int | None = None,
    expected_install_generation: int | None = None,
    expected_activation_generation: int = 0,
    mode: str = "namespaced",
    state: str = "active",
    disposition: str = "absent",
    probe: dict[str, object] | None = None,
    legacy_root: str | Path | None = None,
) -> list[str]:
    return [
        "activation-cas",
        "--context",
        str(layout["install"]),
        "--durable-home",
        str(layout["durable"]),
        "--expected-marketplace-id",
        (
            str(layout["marketplace_id"])
            if expected_marketplace_id is None
            else expected_marketplace_id
        ),
        "--expected-plugin-id",
        expected_plugin_id,
        "--expected-namespace-generation",
        str(
            layout["namespace_generation"]
            if expected_namespace_generation is None
            else expected_namespace_generation
        ),
        "--expected-install-generation",
        str(
            layout["install_generation"]
            if expected_install_generation is None
            else expected_install_generation
        ),
        "--expected-activation-generation",
        str(expected_activation_generation),
        "--activation-mode",
        mode,
        "--activation-state",
        state,
        "--legacy-disposition",
        disposition,
        "--legacy-root",
        str(legacy if legacy_root is None else legacy_root),
        "--legacy-probe-json",
        json.dumps(
            probe
            or {
                "declared": True,
                "result": "absent",
                "checkedAt": "2026-01-01T00:00:00Z",
            },
            separators=(",", ":"),
        ),
    ]


def _runner_command(name: str, arguments: list[str]) -> list[str]:
    if name == "python":
        return [sys.executable, str(PYTHON_SCRIPT), *arguments]
    if name == "posix":
        if BASH is None:
            pytest.skip("Bash runner is unavailable")
        return [BASH, str(POSIX_SCRIPT), *arguments]
    assert POWERSHELL is not None
    mapping = {
        "--payload-root": "-PayloadRoot",
        "--plugin-id": "-PluginId",
        "--source-json": "-SourceJson",
        "--marketplace-key": "-MarketplaceKey",
        "--durable-home": "-DurableHome",
        "--legacy-root": "-LegacyRoot",
        "--legacy-probe-json": "-LegacyProbeJson",
        "--legacy-probe-file": "-LegacyProbeFile",
        "--policy-path": "-PolicyPath",
        "--context": "-Context",
        "--expected-marketplace-id": "-ExpectedMarketplaceId",
        "--expected-plugin-id": "-ExpectedPluginId",
        "--expected-payload-root": "-ExpectedPayloadRoot",
        "--expected-cell-root": "-ExpectedCellRoot",
        "--expected-namespace-generation": "-ExpectedNamespaceGeneration",
        "--expected-install-generation": "-ExpectedInstallGeneration",
        "--expected-activation-generation": "-ExpectedActivationGeneration",
        "--activation-mode": "-ActivationMode",
        "--activation-state": "-ActivationState",
        "--legacy-disposition": "-LegacyDisposition",
    }
    converted = [arguments[0]]
    converted.extend(mapping.get(value, value) for value in arguments[1:])
    return [POWERSHELL, "-NoProfile", "-File", str(LIB / "installation-context.ps1"), *converted]


def _run(
    name: str, arguments: list[str], *, extra_env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    environment.pop("COPILOT_PLUGIN_ROOT", None)
    environment.pop("COPILOT_EXTENSIONS_MAINTENANCE_TOKEN", None)
    environment.update(extra_env or {})
    return subprocess.run(
        _runner_command(name, arguments),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        check=False,
    )


def _snapshot(root: Path) -> dict[str, tuple[str, int, str]]:
    snapshot: dict[str, tuple[str, int, str]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            snapshot[relative] = ("directory", 0, "")
        elif path.is_file():
            content = path.read_bytes()
            snapshot[relative] = (
                "file",
                len(content),
                hashlib.sha256(content).hexdigest(),
            )
        else:
            snapshot[relative] = ("other", 0, "")
    return snapshot


def test_governance_fixture_corpus_covers_required_states() -> None:
    fixtures = json.loads(GOVERNANCE_FIXTURES.read_text(encoding="utf-8"))
    assert fixtures["schema"] == "copilot-extensions.installation-governance-fixtures"
    assert {item["name"] for item in fixtures["policies"]} >= {
        "global-false",
        "global-true",
        "marketplace-overrides-global",
        "plugin-overrides-marketplace",
        "unsupported-version",
        "invalid-known-field",
    }
    assert {item["name"] for item in fixtures["tombstones"]} >= {
        "valid-same-cell",
        "valid-other-cell",
        "missing-destination",
        "unreadable-destination",
        "noncanonical-destination",
        "mismatched-destination",
        "foreign-destination",
        "stale-generation",
        "deactivated-destination",
        "non-file-tombstone",
    }
    assert fixtures["statusPrecedence"][0] == "invalid"
    assert fixtures["statusPrecedence"][-1] == "ready"


def test_python_policy_precedence_and_preactivation_semantics(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(
        policy_path,
        _policy(True, str(layout["marketplace_id"]), plugin_enabled=False),
    )
    result = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert result["policy"] == {
        "path": str(policy_path.resolve()),
        "authoritative": True,
        "state": "valid",
        "scope": "plugin",
        "enabled": False,
        "reason": "policy-plugin-false",
    }
    assert result["desiredMode"] == "legacy"
    assert result["reason"] == "policy-plugin-false"

    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    clean_probe = {
        "declared": True,
        "result": "absent",
        "checkedAt": "2026-01-01T00:00:00Z",
    }
    clean = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy, legacy_probe=clean_probe)
    )
    assert (clean["desiredMode"], clean["actualMode"]) == ("namespaced", "legacy")
    assert (clean["status"], clean["reason"]) == ("ready", "activation-required")
    refused = module.probe_legacy_entrypoint(
        **_api_arguments(layout, profile, legacy, legacy_probe=clean_probe)
    )
    assert refused["allowMutation"] is False
    assert refused["probeReason"] == "namespaced-requested"

    migration = module.probe_legacy_entrypoint(
        **_api_arguments(
            layout,
            profile,
            legacy,
            legacy_probe={
                "declared": False,
                "result": "unknown",
                "checkedAt": None,
            },
        )
    )
    assert migration["status"] == "migration-required"
    assert migration["allowMutation"] is True
    assert migration["probeReason"] == "migration-required"


def test_missing_policy_allows_unowned_legacy_bootstrap(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()

    result = module.probe_legacy_entrypoint(
        **_api_arguments(
            layout,
            profile,
            legacy,
            source_descriptor=None,
            marketplace_key=None,
        )
    )

    assert result["status"] == "provenance-blocked"
    assert result["policy"]["reason"] == "policy-default-false"
    assert result["allowMutation"] is True
    assert result["probeReason"] == "legacy-active"


@pytest.mark.skipif(os.name == "nt", reason="POSIX environment fixture")
def test_activation_validation_and_policy_invalid_preserve_actual_root(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    activation = _activation(layout, environment=_api_environment(profile))
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(
        policy_path,
        {
            "schema": "copilot-extensions.installation-mode",
            "version": 1,
            "installationMode": {"enabled": "invalid"},
        },
    )
    invalid = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert invalid["status"] == "invalid"
    assert invalid["reason"] == "policy-invalid"
    assert invalid["actualMode"] == "namespaced"
    assert invalid["runtimeRoot"] == str(Path(layout["plugin_root"]).resolve())
    assert invalid["activation"] == str(activation.resolve())

    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    _activation(
        layout,
        environment=_api_environment(profile),
        install_generation=1,
    )
    stale = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert stale["status"] == "revalidation-required"
    assert stale["actualMode"] == "namespaced"
    assert stale["runtimeRoot"] == str(Path(layout["plugin_root"]).resolve())

    foreign_environment = _api_environment(profile)
    foreign_environment["wslDistro"] = "OtherDistro"
    _activation(layout, environment=foreign_environment)
    foreign = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert foreign["status"] == "foreign-environment"
    assert foreign["actualMode"] is None
    assert foreign["runtimeRoot"] is None

    _activation(layout, environment=_api_environment(profile))
    _write_json(
        policy_path,
        {
            "schema": "copilot-extensions.installation-mode",
            "version": 1,
            "installationMode": {"enabled": False},
        },
    )
    deactivation = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert deactivation["status"] == "deactivation-required"
    assert deactivation["actualMode"] == "namespaced"

    _activation(
        layout,
        mode="legacy",
        state="deactivated",
        environment=_api_environment(profile),
    )
    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    reactivation = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert reactivation["status"] == "migration-required"
    assert reactivation["actualMode"] == "legacy"


@pytest.mark.skipif(os.name == "nt", reason="POSIX environment fixture")
def test_tombstone_validation_blocks_mutation_and_orphans_fail_closed(
    tmp_path: Path,
) -> None:
    module = _load_module()
    current = _cell_layout(tmp_path, vector_index=0)
    destination = _cell_layout(tmp_path, vector_index=1)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    destination_activation = _activation(
        destination,
        environment=_api_environment(profile),
        generation=7,
    )
    tombstone = legacy / ".installation-ownership.json"
    _write_json(
        tombstone,
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": destination["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str(destination_activation.resolve()),
                "generation": 7,
            },
            "environment": _api_environment(profile),
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    valid = module.probe_legacy_entrypoint(
        **_api_arguments(current, profile, legacy)
    )
    assert valid["legacy"]["disposition"] == "owned-by-other-cell"
    assert valid["allowMutation"] is False
    assert valid["probeReason"] == "legacy-owned-by-other-cell"

    destination_activation.unlink()
    orphaned = module.resolve_installation_mode(
        **_api_arguments(current, profile, legacy)
    )
    assert orphaned["status"] == "orphaned-transfer"
    assert orphaned["reason"] == "orphaned-transfer"


def test_python_api_rejects_non_string_mapping_keys_with_domain_error(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()

    with pytest.raises(
        module.InstallationContextError,
        match="JSON object property names must be strings",
    ):
        module.resolve_installation_mode(
            **_api_arguments(
                layout,
                profile,
                legacy,
                legacy_probe=cast(Mapping[str, object], {
                    1: "invalid",
                    "declared": False,
                    "result": "unknown",
                    "checkedAt": None,
                }),
            )
        )


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.parametrize(
    ("entry_name", "action", "expected_status", "expected_returncode"),
    [
        ("policy", "status", "invalid", 0),
        ("activation", "status", "invalid", 0),
        ("tombstone", "probe-legacy", "orphaned-transfer", 3),
    ],
)
def test_non_file_governance_evidence_fails_closed_across_runners(
    tmp_path: Path,
    runner: str,
    entry_name: str,
    action: str,
    expected_status: str,
    expected_returncode: int,
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    arguments = _cli_arguments(layout, legacy, action=action)

    if entry_name == "policy":
        policy_path = tmp_path / "policy.json"
        policy_path.mkdir()
        arguments.extend(["--policy-path", str(policy_path)])
    elif entry_name == "activation":
        (Path(layout["plugin_root"]) / "installation-activation.json").mkdir()
    else:
        (legacy / ".installation-ownership.json").mkdir()

    result = _run(runner, arguments)

    assert result.returncode == expected_returncode, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == expected_status
    if entry_name == "tombstone":
        assert value["legacy"]["disposition"] == "orphaned-transfer"
        assert value["allowMutation"] is False


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_unactivated_context_receipt_is_not_reported_as_activation(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()

    result = _run(
        runner,
        _cli_arguments(layout, legacy, action="status"),
    )

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["actualMode"] == "legacy"
    assert value["context"] is None
    assert value["installGeneration"] is None


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_dangling_plugin_maintenance_marker_fails_closed(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    marker = Path(layout["plugin_root"]) / "maintenance"
    try:
        marker.symlink_to(marker.with_name("missing-maintenance-target"))
    except OSError:
        pytest.skip("symlink creation unavailable")

    result = _run(
        runner,
        _cli_arguments(layout, legacy, action="probe-legacy"),
    )

    assert result.returncode == 3, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "maintenance-blocked"
    assert value["maintenance"]["state"] == "stale"
    assert value["maintenance"]["scope"] == "plugin"
    assert value["allowMutation"] is False
    assert value["probeReason"] == "maintenance-stale"


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_revalidation_preserves_namespaced_desired_mode_across_runners(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    _activation(layout, install_generation=1)
    policy_path = tmp_path / "policy.json"
    _write_json(policy_path, _policy(False, str(layout["marketplace_id"])))

    result = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy_path,
        ),
    )

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "revalidation-required"
    assert value["actualMode"] == "namespaced"
    assert value["desiredMode"] == "namespaced"


@pytest.mark.skipif(os.name == "nt", reason="Windows paths cannot contain newlines")
@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_namespaced_paths_with_newlines_round_trip_across_runners(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path / "line\nbreak")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    _activation(layout)

    result = _run(
        runner,
        _cli_arguments(layout, legacy, action="status"),
    )

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "deactivation-required"
    assert value["context"] == str(Path(layout["install"]).resolve())
    assert value["runtimeRoot"] == str(Path(layout["plugin_root"]).resolve())


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
@pytest.mark.skipif(os.name == "nt", reason="WSL identity requires a POSIX host")
def test_empty_wsl_identity_is_foreign_across_runners(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    environment = _environment()
    environment["wslDistro"] = ""
    _activation(layout, environment=environment)

    result = _run(
        runner,
        _cli_arguments(layout, legacy, action="status"),
    )

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "foreign-environment"
    assert value["reason"] == "foreign-environment"


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_missing_context_is_structured_across_runners(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    missing_context = tmp_path / "missing-context" / "install.json"
    arguments = _cli_arguments(layout, legacy, action="status")
    arguments.extend(["--context", str(missing_context)])

    result = _run(runner, arguments)

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "invalid"
    assert value["reason"] == "context-invalid"


@pytest.mark.parametrize(
    "scenario",
    [
        "missing",
        "malformed",
        "noncanonical",
        "generation-mismatch",
        "environment-mismatch",
        "generation-stale",
        "deactivated",
    ],
)
def test_invalid_tombstone_destinations_are_orphaned(
    tmp_path: Path, scenario: str
) -> None:
    module = _load_module()
    current = _cell_layout(tmp_path, vector_index=0)
    destination = _cell_layout(tmp_path, vector_index=1)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    destination_environment = _api_environment(profile)
    mode = "legacy" if scenario == "deactivated" else "namespaced"
    state = "deactivated" if scenario == "deactivated" else "active"
    install_generation = 1 if scenario == "generation-stale" else None
    if scenario == "environment-mismatch":
        destination_environment = {**destination_environment}
        destination_environment["wslDistro"] = "OtherDistro"
    destination_activation = _activation(
        destination,
        mode=mode,
        state=state,
        environment=destination_environment,
        install_generation=install_generation,
        generation=7,
    )
    if scenario == "missing":
        destination_activation.unlink()
    elif scenario == "malformed":
        destination_activation.write_text("{", encoding="utf-8")
    activation_path = destination_activation
    if scenario == "noncanonical":
        activation_path = destination_activation.with_name("activation-copy.json")
        activation_path.write_bytes(destination_activation.read_bytes())
    pinned_generation = 8 if scenario == "generation-mismatch" else 7
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": destination["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str(activation_path.resolve()),
                "generation": pinned_generation,
            },
            "environment": _api_environment(profile),
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    result = module.resolve_installation_mode(
        **_api_arguments(current, profile, legacy)
    )
    assert result["status"] == "orphaned-transfer"
    assert result["legacy"]["disposition"] == "orphaned-transfer"


def test_maintenance_precedence_and_stale_sidecar(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    marker = profile / ".copilot-extensions" / "maintenance"
    marker.parent.mkdir()
    marker.touch()
    _write_json(
        marker.with_suffix(".json"),
        {
            "owner": "test",
            "host": "test-host.example",
            "pid": 1234,
            "reason": "maintenance",
            "enteredAt": "2026-01-01T00:00:00Z",
            "expectedUntil": "2026-01-01T01:00:00Z",
        },
    )
    active = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert active["status"] == "maintenance-blocked"
    assert active["reason"] == "maintenance-active"
    assert active["maintenance"]["scope"] == "user"

    _write_json(
        profile / ".copilot-extensions" / "installation-mode.json",
        {
            "schema": "copilot-extensions.installation-mode",
            "version": 1,
            "installationMode": {"enabled": "invalid"},
        },
    )
    invalid_wins = module.resolve_installation_mode(
        **_api_arguments(layout, profile, legacy)
    )
    assert invalid_wins["status"] == "invalid"
    assert invalid_wins["maintenance"]["state"] == "active"

    marker.with_suffix(".json").write_text("{", encoding="utf-8")
    stale = module.resolve_installation_mode(
        **_api_arguments(
            layout,
            profile,
            legacy,
            policy_path=tmp_path / "missing-policy.json",
        )
    )
    assert stale["status"] == "maintenance-blocked"
    assert stale["reason"] == "maintenance-stale"


@pytest.mark.parametrize("runner", ALL_RUNNERS)
def test_maintenance_owner_token_admits_only_its_own_commands(
    tmp_path: Path, runner: str
) -> None:
    import secrets
    import socket
    from datetime import timedelta, timezone

    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    marker = Path(layout["plugin_root"]) / "maintenance"
    marker.touch()
    token = secrets.token_hex(32)
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def sidecar(expected_until: datetime) -> None:
        _write_json(
            marker.with_suffix(".json"),
            {
                "owner": "footprint-migrate",
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "reason": "maintenance",
                "enteredAt": (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expectedUntil": expected_until.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "token": token,
            },
        )

    def status(offered: str | None) -> dict[str, Any]:
        result = _run(
            runner,
            _cli_arguments(
                layout, legacy, action="status", policy_path=tmp_path / "missing.json"
            ),
            extra_env=(
                {"COPILOT_EXTENSIONS_MAINTENANCE_TOKEN": offered} if offered else None
            ),
        )
        assert result.returncode == 0, result.stderr
        assert token not in result.stdout + result.stderr
        return cast(dict[str, Any], json.loads(result.stdout))

    sidecar(now + timedelta(hours=1))
    for offered in (None, "0" * 64, token[:-1]):
        refused = status(offered)
        assert refused["status"] == "maintenance-blocked"
        assert refused["reason"] == "maintenance-active"
    admitted = status(token)
    assert admitted["status"] == "ready"
    assert admitted["maintenance"]["state"] == "active"
    assert set(admitted["maintenance"]) == {"state", "scope", "marker", "sidecar"}

    sidecar(now - timedelta(seconds=30))
    expired = status(token)
    assert expired["status"] == "maintenance-blocked"
    assert expired["reason"] == "maintenance-stale"


def test_maintenance_status_reports_authorization_metadata(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    entered = module.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="upgrade",
        expected_duration_seconds=300,
        durable_home=layout["durable"],
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )

    result = _run(
        "python",
        [
            "maintenance-status",
            "--scope",
            "plugin",
            "--context",
            str(layout["install"]),
            "--expected-marketplace-id",
            str(layout["marketplace_id"]),
            "--expected-plugin-id",
            PLUGIN_ID,
            "--durable-home",
            str(layout["durable"]),
        ],
    )

    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["state"] == "active"
    assert value["scope"] == "plugin"
    assert value["reason"] == "maintenance-active"
    assert value["owner"] == "test-owner"
    assert value["authorization"]["state"] == "ready"
    assert value["authorization"]["tokenPresent"] is True
    assert value["authorization"]["marketplaceId"] == layout["marketplace_id"]
    assert value["authorization"]["pluginId"] == PLUGIN_ID
    assert value["authorization"]["context"] == str(Path(layout["install"]).resolve())
    assert Path(entered["marker"]).exists()


def test_maintenance_release_requires_matching_token(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    token = module.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="upgrade",
        expected_duration_seconds=300,
        durable_home=layout["durable"],
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )["token"]
    args = [
        "maintenance-release",
        "--scope",
        "plugin",
        "--context",
        str(layout["install"]),
        "--expected-marketplace-id",
        str(layout["marketplace_id"]),
        "--expected-plugin-id",
        PLUGIN_ID,
        "--durable-home",
        str(layout["durable"]),
        "--maintenance-token",
    ]

    wrong = _run("python", [*args, "wrong-token"])
    assert wrong.returncode == 1
    assert "does not match" in wrong.stderr

    released = _run("python", [*args, token])
    assert released.returncode == 0, released.stderr
    assert json.loads(released.stdout)["released"] is True

    replay = _run("python", [*args, token])
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["reason"] == "maintenance-absent"


def test_activation_cas_requires_matching_maintenance_token(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    profile = tmp_path / "profile"
    profile.mkdir()
    token = module.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="upgrade",
        expected_duration_seconds=300,
        durable_home=layout["durable"],
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )["token"]

    with pytest.raises(module.InstallationContextError, match="--maintenance-token"):
        module.compare_and_swap_activation(
            context=layout["install"],
            expected_marketplace_id=layout["marketplace_id"],
            expected_plugin_id=PLUGIN_ID,
            expected_namespace_generation=layout["namespace_generation"],
            expected_install_generation=layout["install_generation"],
            expected_activation_generation=0,
            activation_mode="namespaced",
            activation_state="active",
            legacy_disposition="absent",
            legacy_probe={
                "declared": True,
                "result": "absent",
                "checkedAt": "2026-01-01T00:00:00Z",
            },
            durable_home=layout["durable"],
            legacy_root=legacy,
            maintenance_token=None,
            environment={},
            os_profile=profile,
            platform="windows" if os.name == "nt" else "posix",
            wsl_distro=None,
        )
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()

    with pytest.raises(module.InstallationContextError, match="does not match"):
        module.compare_and_swap_activation(
            context=layout["install"],
            expected_marketplace_id=layout["marketplace_id"],
            expected_plugin_id=PLUGIN_ID,
            expected_namespace_generation=layout["namespace_generation"],
            expected_install_generation=layout["install_generation"],
            expected_activation_generation=0,
            activation_mode="namespaced",
            activation_state="active",
            legacy_disposition="absent",
            legacy_probe={
                "declared": True,
                "result": "absent",
                "checkedAt": "2026-01-01T00:00:00Z",
            },
            durable_home=layout["durable"],
            legacy_root=legacy,
            maintenance_token="wrong-token",
            environment={},
            os_profile=profile,
            platform="windows" if os.name == "nt" else "posix",
            wsl_distro=None,
        )
    allowed = module.compare_and_swap_activation(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=0,
        activation_mode="namespaced",
        activation_state="active",
        legacy_disposition="absent",
        legacy_probe={
            "declared": True,
            "result": "absent",
            "checkedAt": "2026-01-01T00:00:00Z",
        },
        durable_home=layout["durable"],
        legacy_root=legacy,
        maintenance_token=token,
        environment={},
        os_profile=profile,
        platform="windows" if os.name == "nt" else "posix",
        wsl_distro=None,
    )
    assert allowed["status"] == "ready"
    assert allowed["activationChanged"] is True


def test_attribute_legacy_state_publishes_tombstone_and_activation(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")

    result = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        maintenance_token=None,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "ready"
    assert result["reason"] == "legacy-attributed"
    assert result["tombstoneChanged"] is True
    assert result["activationChanged"] is True
    assert {item["identity"] for item in result["attributedItems"]} == {
        f".{PLUGIN_ID}",
        f".local/bin/{PLUGIN_ID}",
    }
    tombstone = json.loads((legacy / ".installation-ownership.json").read_text(encoding="utf-8"))
    assert tombstone["marketplaceId"] == layout["marketplace_id"]
    assert tombstone["activation"]["generation"] == 1
    assert tombstone["attribution"]["kind"] == "explicit-legacy-attribution"
    assert {item["identity"] for item in tombstone["attribution"]["items"]} == {
        f".{PLUGIN_ID}",
        f".local/bin/{PLUGIN_ID}",
    }
    activation = json.loads((Path(layout["plugin_root"]) / "installation-activation.json").read_text(encoding="utf-8"))
    assert activation["mode"] == "namespaced"
    assert activation["legacy"]["disposition"] == "retained-inert"
    assert activation["legacy"]["probe"]["result"] == "present"


def test_attribute_legacy_state_preserves_ambiguous_existing_owner(tmp_path: Path) -> None:
    module = _load_module()
    current = _cell_layout(tmp_path, vector_index=0)
    destination = _cell_layout(tmp_path, vector_index=1)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    activation = _activation(
        destination,
        generation=7,
        environment=environment,
    )
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": destination["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {"path": str(activation.resolve()), "generation": 7},
            "environment": environment,
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    original = (legacy / ".installation-ownership.json").read_bytes()

    result = module.attribute_legacy_state(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=current["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "preserved"
    assert result["reason"] == "owned-by-other-cell"
    assert all(item["classification"] == "ambiguous" for item in result["preservedItems"])
    assert (legacy / ".installation-ownership.json").read_bytes() == original
    assert not (Path(current["plugin_root"]) / "installation-activation.json").exists()


def test_attribute_legacy_state_preserves_orphaned_transfer(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": layout["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str((Path(layout["plugin_root"]) / "installation-activation.json").resolve()),
                "generation": 4,
            },
            "environment": environment,
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    original = (legacy / ".installation-ownership.json").read_bytes()

    result = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "preserved"
    assert result["reason"] == "orphaned-transfer"
    assert all(item["classification"] == "orphaned" for item in result["preservedItems"])
    assert (legacy / ".installation-ownership.json").read_bytes() == original
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()


def test_attribute_legacy_state_is_idempotent(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    arguments: _LockedAttributionArguments = dict(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    first = module.attribute_legacy_state(**arguments)
    tombstone = (legacy / ".installation-ownership.json").read_bytes()
    activation = (Path(layout["plugin_root"]) / "installation-activation.json").read_bytes()
    second = module.attribute_legacy_state(**arguments)

    assert first["reason"] == "legacy-attributed"
    assert second["reason"] == "already-attributed"
    assert second["activationChanged"] is False
    assert second["tombstoneChanged"] is False
    assert (legacy / ".installation-ownership.json").read_bytes() == tombstone
    assert (Path(layout["plugin_root"]) / "installation-activation.json").read_bytes() == activation


def test_attribute_legacy_state_requires_legacy_lock_and_install_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    arguments: _AttributionArguments = dict(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    class FailingLock:
        def __enter__(self) -> NoReturn:
            raise module.InstallationContextError("legacy lock remained busy")

        def __exit__(
            self, exc_type: type[BaseException] | None,
            exc: BaseException | None, tb: TracebackType | None,
        ) -> Literal[False]:
            return False

    with pytest.raises(module.InstallationContextError, match="legacy lock remained busy"):
        module.attribute_legacy_state(
            **arguments,
            legacy_lock=FailingLock(),
        )

    original_acquire = module._DirectoryLock.acquire

    def fail_install(self: _production._DirectoryLock) -> None:
        if self.kind == "install":
            raise module.InstallationContextError("Installation lock 'install' remained busy.")
        return original_acquire(self)

    monkeypatch.setattr(module._DirectoryLock, "acquire", fail_install)
    with pytest.raises(module.InstallationContextError, match="remained busy"):
        module.attribute_legacy_state(
            **arguments,
            legacy_lock=nullcontext(),
        )
    assert not (legacy / ".installation-ownership.json").exists()
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()


def test_deactivate_installation_rolls_back_attribution_and_records_it(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")

    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    result = module.deactivate_installation(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=attributed["activationGeneration"],
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "ready"
    assert result["reason"] == "legacy-attribution-rolled-back"
    assert result["recordChanged"] is True
    assert result["tombstoneChanged"] is True
    assert result["activationChanged"] is True
    assert not (legacy / ".installation-ownership.json").exists()
    activation = json.loads(
        (Path(layout["plugin_root"]) / "installation-activation.json").read_text(
            encoding="utf-8"
        )
    )
    assert activation["mode"] == "legacy"
    assert activation["state"] == "deactivated"
    assert activation["generation"] == 2
    assert activation["legacy"]["disposition"] == "restored"
    record = json.loads(Path(result["record"]).read_text(encoding="utf-8"))
    assert record["target"]["kind"] == "legacy-attribution-rollback"
    assert record["target"]["activation"]["generation"] == 1
    assert record["target"]["tombstone"]["attribution"]["kind"] == "explicit-legacy-attribution"
    assert record["result"]["activation"]["generation"] == 2
    assert record["result"]["activation"]["mode"] == "legacy"
    assert record["result"]["tombstone"]["cleared"] is True


def test_deactivate_installation_is_idempotent_for_same_target(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    arguments: _LockedDeactivationArguments = dict(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=attributed["activationGeneration"],
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    first = module.deactivate_installation(**arguments)
    record = Path(first["record"]).read_bytes()
    activation = (Path(layout["plugin_root"]) / "installation-activation.json").read_bytes()
    second = module.deactivate_installation(**arguments)

    assert first["reason"] == "legacy-attribution-rolled-back"
    assert second["reason"] == "already-rolled-back"
    assert second["recordChanged"] is False
    assert second["activationChanged"] is False
    assert Path(first["record"]).read_bytes() == record
    assert (Path(layout["plugin_root"]) / "installation-activation.json").read_bytes() == activation


def test_deactivate_installation_preserves_ambiguous_tombstone_target(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    result = module.deactivate_installation(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=1,
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expect_tombstone_absent=True,
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "preserved"
    assert result["reason"] == "tombstone-present"
    assert (legacy / ".installation-ownership.json").exists()


def test_deactivate_installation_requires_matching_maintenance_token(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    token = module.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="rollback",
        expected_duration_seconds=300,
        durable_home=layout["durable"],
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )["token"]

    with pytest.raises(module.InstallationContextError, match="--maintenance-token"):
        module.deactivate_installation(
            context=layout["install"],
            expected_marketplace_id=layout["marketplace_id"],
            expected_plugin_id=PLUGIN_ID,
            expected_namespace_generation=layout["namespace_generation"],
            expected_install_generation=layout["install_generation"],
            expected_activation_generation=attributed["activationGeneration"],
            legacy_root=legacy,
            legacy_probe={
                "declared": True,
                "result": "present",
                "checkedAt": "2026-01-01T00:10:00Z",
            },
            expected_tombstone_activation_generation=attributed["activationGeneration"],
            legacy_lock=nullcontext(),
            durable_home=layout["durable"],
            maintenance_token=None,
            environment={},
            os_profile=profile,
            platform=str(environment["platform"]),
            wsl_distro=environment["wslDistro"],
        )
    with pytest.raises(module.InstallationContextError, match="does not match"):
        module.deactivate_installation(
            context=layout["install"],
            expected_marketplace_id=layout["marketplace_id"],
            expected_plugin_id=PLUGIN_ID,
            expected_namespace_generation=layout["namespace_generation"],
            expected_install_generation=layout["install_generation"],
            expected_activation_generation=attributed["activationGeneration"],
            legacy_root=legacy,
            legacy_probe={
                "declared": True,
                "result": "present",
                "checkedAt": "2026-01-01T00:10:00Z",
            },
            expected_tombstone_activation_generation=attributed["activationGeneration"],
            legacy_lock=nullcontext(),
            durable_home=layout["durable"],
            maintenance_token="wrong-token",
            environment={},
            os_profile=profile,
            platform=str(environment["platform"]),
            wsl_distro=environment["wslDistro"],
        )
    allowed = module.deactivate_installation(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=attributed["activationGeneration"],
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        maintenance_token=token,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    assert allowed["reason"] == "legacy-attribution-rolled-back"


def test_deactivate_installation_requires_legacy_lock_and_install_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    arguments: _DeactivationArguments = dict(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=attributed["activationGeneration"],
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    class FailingLock:
        def __enter__(self) -> NoReturn:
            raise module.InstallationContextError("legacy lock remained busy")

        def __exit__(
            self, exc_type: type[BaseException] | None,
            exc: BaseException | None, tb: TracebackType | None,
        ) -> Literal[False]:
            return False

    with pytest.raises(module.InstallationContextError, match="legacy lock remained busy"):
        module.deactivate_installation(
            **arguments,
            legacy_lock=FailingLock(),
        )

    original_acquire = module._DirectoryLock.acquire

    def fail_install(self: _production._DirectoryLock) -> None:
        if self.kind == "install":
            raise module.InstallationContextError("Installation lock 'install' remained busy.")
        return original_acquire(self)

    monkeypatch.setattr(module._DirectoryLock, "acquire", fail_install)
    with pytest.raises(module.InstallationContextError, match="remained busy"):
        module.deactivate_installation(
            **arguments,
            legacy_lock=nullcontext(),
        )
    assert (legacy / ".installation-ownership.json").exists()
    activation = json.loads(
        (Path(layout["plugin_root"]) / "installation-activation.json").read_text(
            encoding="utf-8"
        )
    )
    assert activation["mode"] == "namespaced"


def test_deactivate_installation_allows_successor_cell_after_rollback(
    tmp_path: Path,
) -> None:
    module = _load_module()
    current = _cell_layout(tmp_path, vector_index=0)
    successor = _cell_layout(tmp_path, vector_index=1)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    first = module.attribute_legacy_state(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=current["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    module.deactivate_installation(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=current["namespace_generation"],
        expected_install_generation=current["install_generation"],
        expected_activation_generation=first["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=first["activationGeneration"],
        legacy_lock=nullcontext(),
        durable_home=current["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    claimed = module.attribute_legacy_state(
        context=successor["install"],
        expected_marketplace_id=successor["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=successor["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    assert claimed["reason"] == "legacy-attributed"
    tombstone = json.loads(
        (legacy / ".installation-ownership.json").read_text(encoding="utf-8")
    )
    assert tombstone["marketplaceId"] == successor["marketplace_id"]


def test_retire_legacy_compatibility_requires_proven_ownership(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    activation = _activation(layout, generation=1, environment=environment)

    result = module.retire_legacy_compatibility(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=1,
        legacy_root=legacy,
        retirement_id="global-binstubs",
        legacy_items=[_legacy_items(profile)[1]],
        health_report=_retirement_health(),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert activation.exists()
    assert result["status"] == "preserved"
    assert result["reason"] == "ownership-unproven"
    assert command.exists()
    assert result["record"] is None


def test_retire_legacy_compatibility_requires_healthy_destination(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    result = module.retire_legacy_compatibility(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        retirement_id="global-binstubs",
        legacy_items=[_legacy_items(profile)[1]],
        health_report=_retirement_health(
            status="blocked",
            reason="cell-runtime-unhealthy",
        ),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "preserved"
    assert result["reason"] == "cell-runtime-unhealthy"
    assert command.exists()
    assert result["record"] is None


def test_retire_legacy_compatibility_publishes_auditable_record(tmp_path: Path) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    arguments: _RetirementArguments = dict(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        retirement_id="global-binstubs",
        legacy_items=[_legacy_items(profile)[1]],
        health_report=_retirement_health(),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    first = module.retire_legacy_compatibility(**arguments)

    assert first["status"] == "ready"
    assert first["reason"] == "legacy-compatibility-retired"
    assert first["recordChanged"] is True
    assert not command.exists()
    record = Path(first["record"])
    assert record.exists()
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["schema"] == "copilot-extensions.legacy-retirement"
    assert payload["target"]["id"] == "global-binstubs"
    assert payload["target"]["health"]["status"] == "ready"
    assert payload["result"]["items"][0]["disposition"] == "removed"

    second = module.retire_legacy_compatibility(**arguments)

    assert second["status"] == "ready"
    assert second["reason"] == "already-retired"
    assert second["recordChanged"] is False
    assert Path(second["record"]).read_bytes() == record.read_bytes()
    assert payload["target"]["tombstone"]["path"].endswith(".installation-ownership.json")


def test_loop_recheck_establishes_baseline_and_proceeds_when_unchanged(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    _activation(layout, environment=environment)

    first = module.recheck_loop_governance(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    second = module.recheck_loop_governance(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=layout["durable"],
        baseline=first["baseline"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert first["status"] == "ready"
    assert first["reason"] == "baseline-established"
    assert second["status"] == "ready"
    assert second["reason"] == "current"


def test_loop_recheck_backs_off_for_active_maintenance(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    _activation(layout, environment=environment)
    module.enter_maintenance(
        scope="plugin",
        owner="test-owner",
        reason="upgrade",
        expected_duration_seconds=300,
        durable_home=layout["durable"],
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    result = module.recheck_loop_governance(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "backoff"
    assert result["reason"] == "maintenance-active"


def test_loop_recheck_detects_concurrent_deactivation_generation_change(
    tmp_path: Path,
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(policy_path, _policy(True, str(layout["marketplace_id"])))
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    attributed = module.attribute_legacy_state(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    baseline = module.recheck_loop_governance(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )["baseline"]
    module.deactivate_installation(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        expected_namespace_generation=layout["namespace_generation"],
        expected_install_generation=layout["install_generation"],
        expected_activation_generation=attributed["activationGeneration"],
        legacy_root=legacy,
        legacy_probe={
            "declared": True,
            "result": "present",
            "checkedAt": "2026-01-01T00:10:00Z",
        },
        expected_tombstone_activation_generation=attributed["activationGeneration"],
        legacy_lock=nullcontext(),
        durable_home=layout["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    result = module.recheck_loop_governance(
        context=layout["install"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=layout["durable"],
        baseline=baseline,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "revalidation-required"
    assert result["reason"] == "generation-changed"


def test_loop_recheck_detects_tombstone_ownership_change(
    tmp_path: Path,
) -> None:
    module = _load_module()
    current = _cell_layout(tmp_path, vector_index=0)
    successor = _cell_layout(tmp_path, vector_index=1)
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = _profile_environment(profile)
    legacy = profile / f".{PLUGIN_ID}"
    legacy.mkdir()
    policy_path = profile / ".copilot-extensions" / "installation-mode.json"
    _write_json(policy_path, _policy(True, str(current["marketplace_id"])))
    command = profile / ".local" / "bin" / PLUGIN_ID
    command.parent.mkdir(parents=True)
    command.write_text("legacy wrapper\n", encoding="utf-8")
    module.attribute_legacy_state(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        legacy_items=_legacy_items(profile),
        legacy_lock=nullcontext(),
        durable_home=current["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )
    baseline = module.recheck_loop_governance(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=current["durable"],
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )["baseline"]
    successor_activation = _activation(
        successor,
        environment=environment,
        generation=7,
    )
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": successor["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str(successor_activation.resolve()),
                "generation": 7,
            },
            "environment": environment,
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )

    result = module.recheck_loop_governance(
        context=current["install"],
        expected_marketplace_id=current["marketplace_id"],
        expected_plugin_id=PLUGIN_ID,
        legacy_root=legacy,
        durable_home=current["durable"],
        baseline=baseline,
        environment={},
        os_profile=profile,
        platform=str(environment["platform"]),
        wsl_distro=environment["wslDistro"],
    )

    assert result["status"] == "revalidation-required"
    assert result["reason"] == "tombstone-changed"


def test_stale_maintenance_status_reports_dead_owner_without_clearing_marker(
    tmp_path: Path,
) -> None:
    layout = _cell_layout(tmp_path)
    marker = Path(layout["plugin_root"]) / "maintenance"
    marker.touch()
    _write_json(
        marker.with_name("maintenance.json"),
        {
            "schema": "copilot-extensions.installation-maintenance",
            "version": 1,
            "owner": "test-owner",
            "host": "test-host.example",
            "pid": 999999,
            "reason": "upgrade",
            "enteredAt": "2026-01-01T00:00:00Z",
            "expectedUntil": "2099-01-01T00:00:00Z",
            "token": "a" * 48,
            "marketplaceId": layout["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "context": str(Path(layout["install"]).resolve()),
            "namespaceGeneration": layout["namespace_generation"],
            "installGeneration": layout["install_generation"],
        },
    )

    module = _load_module()
    maintenance = module._maintenance_inspection(
        profile=tmp_path / "profile",
        plugin_root=Path(layout["plugin_root"]),
        current_time=module._parse_rfc3339_utc("2026-01-01T00:30:00Z", "current"),
        host="test-host.example",
        pid_is_live=lambda _pid: False,
    )

    assert maintenance["state"] == "stale"
    assert maintenance["reason"] == "owner-dead"
    assert marker.exists()
    assert marker.with_name("maintenance.json").exists()


def test_remote_maintenance_probe_fails_closed_on_unreachable_or_ambiguous_output() -> None:
    module = _load_module()

    unreachable = module.probe_remote_maintenance(
        [sys.executable, "-c", "raise SystemExit(23)"]
    )
    assert unreachable["state"] == "unknown"
    assert unreachable["reason"] == "maintenance-unknown"

    ambiguous = module.probe_remote_maintenance(
        [sys.executable, "-c", "print('{\"state\":\"active\"}')"]
    )
    assert ambiguous["state"] == "unknown"
    assert ambiguous["reason"] == "maintenance-unknown"


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.parametrize("pointer_exists", [False, True])
@pytest.mark.installation_context_smoke
def test_status_and_probe_cli_parity_and_read_only(
    tmp_path: Path, runner: str, pointer_exists: bool
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    policy = tmp_path / "policy.json"
    _write_json(policy, _policy(True, str(layout["marketplace_id"])))
    probe = {"declared": True, "result": "absent", "checkedAt": None}
    if pointer_exists:
        pointer = Path(layout["durable"]) / PLUGIN_ID / "runtime-root"
        pointer.parent.mkdir()
        pointer.write_text("retained-foreign-pointer\n", encoding="utf-8")
    before = {
        name: (value, (tmp_path / name).stat().st_mtime_ns)
        for name, value in _snapshot(tmp_path).items()
    }
    status = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            probe=probe,
            policy_path=policy,
        ),
    )
    assert status.returncode == 0, status.stderr
    value = json.loads(status.stdout)
    assert value["schema"] == "copilot-extensions.installation-resolution"
    assert value["policy"] == {
        "path": str(policy.resolve()),
        "authoritative": False,
        "state": "valid",
        "scope": "marketplace",
        "enabled": True,
        "reason": "policy-injected-non-authoritative",
    }
    assert value["status"] == "ready"
    assert value["desiredMode"] == "legacy"
    assert set(value["maintenance"]) == {"state", "scope", "marker", "sidecar"}

    assert {
        name: (entry, (tmp_path / name).stat().st_mtime_ns)
        for name, entry in _snapshot(tmp_path).items()
    } == before

    allowed = _run(
        runner,
        _cli_arguments(layout, legacy, action="probe-legacy"),
    )
    assert allowed.returncode == 0, allowed.stderr
    decision = json.loads(allowed.stdout)
    assert decision["allowMutation"] is True
    assert decision["probeReason"] == "legacy-active"
    assert {
        name: (entry, (tmp_path / name).stat().st_mtime_ns)
        for name, entry in _snapshot(tmp_path).items()
    } == before


@pytest.mark.parametrize("namespaced", [False, True])
@pytest.mark.installation_context_smoke
def test_diagnostic_api_never_enters_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespaced: bool
) -> None:
    module = _load_module()
    layout = _cell_layout(tmp_path)
    profile = tmp_path / "profile"
    legacy = tmp_path / "legacy"
    profile.mkdir()
    legacy.mkdir()
    environment = _profile_environment(profile)
    if namespaced:
        _activation(layout, environment=environment)
    arguments = _api_arguments(
        layout, profile, legacy,
        platform=environment["platform"], wsl_distro=environment["wslDistro"],
    )
    before = _snapshot(tmp_path)

    def refuse_mutation(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("diagnostic entered installation mutation")

    for name in (
        "_atomic_write_json",
        "_atomic_write_text",
        "stamp_context",
        "compare_and_swap_activation",
        "_DirectoryLock",
    ):
        monkeypatch.setattr(module, name, refuse_mutation)
    result = module.resolve_installation_mode(**arguments)
    decision = module.probe_legacy_entrypoint(**arguments)
    assert result["actualMode"] == ("namespaced" if namespaced else "legacy"), result
    assert decision["allowMutation"] is (not namespaced)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.installation_context_smoke
def test_policy_precedence_evidence_matches_across_runners(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    marketplace_id = str(layout["marketplace_id"])
    cases = [
        (
            "default",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 1,
            },
            ("valid", "default", False, "policy-injected-non-authoritative"),
        ),
        (
            "global",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 1,
                "installationMode": {"enabled": True},
            },
            ("valid", "global", True, "policy-injected-non-authoritative"),
        ),
        (
            "marketplace",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 1,
                "installationMode": {
                    "enabled": True,
                    "marketplaces": {marketplace_id: {"enabled": False}},
                },
            },
            ("valid", "marketplace", False, "policy-injected-non-authoritative"),
        ),
        (
            "plugin",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 1,
                "installationMode": {
                    "enabled": False,
                    "marketplaces": {
                        marketplace_id: {
                            "enabled": False,
                            "plugins": {PLUGIN_ID: {"enabled": True}},
                        }
                    },
                },
            },
            ("valid", "plugin", True, "policy-injected-non-authoritative"),
        ),
        (
            "unsupported-version",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 2,
                "installationMode": {"enabled": True},
            },
            ("unsupported", "default", None, "policy-version-unsupported"),
        ),
        (
            "invalid",
            {
                "schema": "copilot-extensions.installation-mode",
                "version": 1,
                "installationMode": {"enabled": "true"},
            },
            ("invalid", "default", None, "policy-invalid"),
        ),
    ]
    if runner != "python" and not EXHAUSTIVE_ADAPTERS:
        cases = [
            case
            for case in cases
            if case[0] in {"default", "unsupported-version", "invalid"}
        ]
    for name, document, expected in cases:
        policy = tmp_path / f"policy-{name}.json"
        _write_json(policy, document)
        result = _run(
            runner,
            _cli_arguments(
                layout,
                legacy,
                action="status",
                policy_path=policy,
            ),
        )
        assert result.returncode == 0, result.stderr
        evidence = json.loads(result.stdout)["policy"]
        assert (
            evidence["state"],
            evidence["scope"],
            evidence["enabled"],
            evidence["reason"],
        ) == expected


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.installation_context_smoke
def test_active_namespaced_cli_is_visible_and_probe_refuses(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    activation = _activation(layout)
    injected_policy = tmp_path / "missing-policy.json"
    before = _snapshot(tmp_path)
    status = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=injected_policy,
        ),
    )
    assert status.returncode == 0, status.stderr
    value = json.loads(status.stdout)
    assert value["status"] == "ready"
    assert value["reason"] == "namespaced-active"
    assert value["desiredMode"] == "namespaced"
    assert value["actualMode"] == "namespaced"
    assert value["runtimeRoot"] == str(Path(layout["plugin_root"]).resolve())
    assert value["activation"] == str(activation.resolve())

    refused = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="probe-legacy",
            policy_path=injected_policy,
        ),
    )
    assert refused.returncode == 3, refused.stderr
    decision = json.loads(refused.stdout)
    assert decision["allowMutation"] is False
    assert decision["probeReason"] == "namespaced-active"
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_malformed_invocation_probe_is_exit_one(tmp_path: Path, runner: str) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    arguments = _cli_arguments(layout, legacy, action="status")
    arguments.extend(["--legacy-probe-json", "{"])
    result = _run(runner, arguments)
    assert result.returncode == 1
    assert not result.stdout


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_probe_input_requires_checked_at_and_one_source(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    missing_checked = _cli_arguments(layout, legacy, action="status")
    missing_checked.extend(
        [
            "--legacy-probe-json",
            '{"declared":true,"result":"absent"}',
        ]
    )
    missing_result = _run(runner, missing_checked)
    assert missing_result.returncode == 1
    assert not missing_result.stdout

    probe_file = tmp_path / "probe.json"
    _write_json(
        probe_file,
        {"declared": False, "result": "unknown", "checkedAt": None},
    )
    duplicate_source = _cli_arguments(layout, legacy, action="status")
    duplicate_source.extend(
        [
            "--legacy-probe-json",
            '{"declared":false,"result":"unknown","checkedAt":null}',
            "--legacy-probe-file",
            str(probe_file),
        ]
    )
    duplicate_result = _run(runner, duplicate_source)
    assert duplicate_result.returncode == 1
    assert not duplicate_result.stdout

    relative_policy = _cli_arguments(layout, legacy, action="status")
    relative_policy.extend(["--policy-path", "relative-policy.json"])
    relative_result = _run(runner, relative_policy)
    assert relative_result.returncode == 1
    assert not relative_result.stdout


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_expected_on_disk_corruption_is_structured(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    policy = tmp_path / "policy.json"
    policy.write_text("{", encoding="utf-8")
    invalid_policy = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert invalid_policy.returncode == 0, invalid_policy.stderr
    assert json.loads(invalid_policy.stdout)["status"] == "invalid"

    policy.unlink()
    activation = Path(layout["plugin_root"]) / "installation-activation.json"
    activation.write_text("{", encoding="utf-8")
    invalid_activation = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert invalid_activation.returncode == 0, invalid_activation.stderr
    assert json.loads(invalid_activation.stdout)["status"] == "invalid"

    activation_value: dict[str, Any] = {
        "schema": "copilot-extensions.installation-activation",
        "version": 1,
        "marketplaceId": layout["marketplace_id"],
        "pluginId": PLUGIN_ID,
        "mode": "namespaced",
        "state": "active",
        "environment": _environment(),
        "context": str(Path(layout["install"]).resolve()),
        "namespaceGeneration": layout["namespace_generation"],
        "installGeneration": layout["install_generation"],
        "generation": 3,
        "legacy": {
            "disposition": "absent",
            "probe": {"declared": True, "result": "absent"},
        },
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
    }
    _write_json(activation, activation_value)
    missing_checked = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert missing_checked.returncode == 0, missing_checked.stderr
    missing_value = json.loads(missing_checked.stdout)
    assert missing_value["status"] == "invalid"
    assert missing_value["reason"] == "activation-invalid"

    activation_value["legacy"]["probe"]["checkedAt"] = None
    del activation_value["environment"]["wslDistro"]
    _write_json(activation, activation_value)
    missing_environment_field = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert missing_environment_field.returncode == 0
    missing_environment_value = json.loads(missing_environment_field.stdout)
    assert missing_environment_value["status"] == "invalid"
    assert missing_environment_value["reason"] == "activation-invalid"

    activation.unlink()
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": layout["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str(activation.resolve()),
                "generation": 1,
            },
            "environment": _environment(),
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    orphaned = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert orphaned.returncode == 0, orphaned.stderr
    assert json.loads(orphaned.stdout)["status"] == "orphaned-transfer"

    (legacy / ".installation-ownership.json").unlink()
    marker = Path(layout["plugin_root"]) / "maintenance"
    marker.touch()
    marker.with_suffix(".json").write_text("{", encoding="utf-8")
    stale = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert stale.returncode == 0, stale.stderr
    stale_value = json.loads(stale.stdout)
    assert stale_value["status"] == "maintenance-blocked"
    assert stale_value["reason"] == "maintenance-stale"


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_invalid_context_is_structured_not_invocation_failure(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    Path(layout["install"]).write_text("{", encoding="utf-8")
    arguments = [
        "status",
        "--context",
        str(layout["install"]),
        "--expected-marketplace-id",
        str(layout["marketplace_id"]),
        "--expected-plugin-id",
        PLUGIN_ID,
        "--durable-home",
        str(layout["durable"]),
        "--legacy-root",
        str(legacy),
        "--policy-path",
        str(tmp_path / "missing-policy.json"),
    ]
    result = _run(runner, arguments)
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "invalid"
    assert value["pluginId"] == PLUGIN_ID
    assert value["actualMode"] is None
    assert value["runtimeRoot"] is None


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_activation_cas_publishes_exact_environment_receipt(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    result = _run(runner, _activation_cas_arguments(layout, legacy))
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "ready"
    assert value["activationChanged"] is True
    assert value["activationGeneration"] == 1
    assert value["namespaceGeneration"] == layout["namespace_generation"]
    assert value["installGeneration"] == layout["install_generation"]
    assert value["environment"] == _environment()
    assert value["operative"] is False

    activation = Path(value["activation"])
    receipt = json.loads(activation.read_text(encoding="utf-8"))
    assert receipt["environment"] == _environment()
    assert receipt["namespaceGeneration"] == layout["namespace_generation"]
    assert receipt["installGeneration"] == layout["install_generation"]
    assert receipt["generation"] == 1
    assert activation.read_bytes().endswith(b"\n")
    assert not activation.read_bytes().startswith(b"\xef\xbb\xbf")
    status = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=tmp_path / "missing-policy.json",
        ),
    )
    assert status.returncode == 0, status.stderr
    status_value = json.loads(status.stdout)
    assert status_value["status"] == "ready"
    assert status_value["actualMode"] == "namespaced"
    assert status_value["activationGeneration"] == 1


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.parametrize(
    ("expected_marketplace_id", "expected_plugin_id"),
    [
        ("", PLUGIN_ID),
        ("../escape", PLUGIN_ID),
        (None, ""),
        (None, "../escape"),
    ],
)
def test_activation_cas_rejects_invalid_expected_identity_before_locking(
    tmp_path: Path,
    runner: str,
    expected_marketplace_id: str | None,
    expected_plugin_id: str,
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    durable = Path(layout["durable"])
    before = sorted(
        path.relative_to(durable).as_posix() for path in durable.rglob("*")
    )
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_marketplace_id=expected_marketplace_id,
            expected_plugin_id=expected_plugin_id,
        ),
    )
    assert result.returncode != 0
    after = sorted(
        path.relative_to(durable).as_posix() for path in durable.rglob("*")
    )
    assert after == before


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_activation_cas_requires_absolute_legacy_root(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            legacy_root="relative-legacy",
        ),
    )
    assert result.returncode != 0
    assert "absolute" in result.stderr
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
@pytest.mark.parametrize("context_value", [None, ""])
def test_activation_cas_requires_explicit_context_argument(
    tmp_path: Path, runner: str, context_value: str | None
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    arguments = _activation_cas_arguments(layout, legacy)
    context_index = arguments.index("--context")
    if context_value is None:
        del arguments[context_index : context_index + 2]
    else:
        arguments[context_index + 1] = context_value
    environment = os.environ.copy()
    environment["COPILOT_EXTENSIONS_CONTEXT"] = str(layout["install"])
    environment.pop("COPILOT_PLUGIN_ROOT", None)
    result = subprocess.run(
        _runner_command(runner, arguments),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
    )
    assert result.returncode != 0
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_activation_cas_rejects_each_stale_generation_without_publication(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    first = _run(runner, _activation_cas_arguments(layout, legacy))
    assert first.returncode == 0, first.stderr
    activation = Path(json.loads(first.stdout)["activation"])
    original = activation.read_bytes()

    stale_activation = _run(runner, _activation_cas_arguments(layout, legacy))
    assert stale_activation.returncode == 0, stale_activation.stderr
    stale_activation_value = json.loads(stale_activation.stdout)
    assert stale_activation_value["status"] == "revalidation-required"
    assert stale_activation_value["activationGeneration"] == 1
    assert activation.read_bytes() == original

    namespace = Path(layout["namespace"])
    namespace_receipt = json.loads(namespace.read_text(encoding="utf-8"))
    namespace_receipt["generation"] = int(layout["namespace_generation"]) + 1
    _write_json(namespace, namespace_receipt)
    stale_namespace = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=1,
        ),
    )
    assert stale_namespace.returncode == 0, stale_namespace.stderr
    stale_namespace_value = json.loads(stale_namespace.stdout)
    assert stale_namespace_value["status"] == "revalidation-required"
    assert stale_namespace_value["namespaceGeneration"] == (
        int(layout["namespace_generation"]) + 1
    )
    assert activation.read_bytes() == original

    namespace_receipt["generation"] = int(layout["namespace_generation"])
    _write_json(namespace, namespace_receipt)
    install = Path(layout["install"])
    install_receipt = json.loads(install.read_text(encoding="utf-8"))
    install_receipt["generation"] = int(layout["install_generation"]) + 1
    _write_json(install, install_receipt)
    stale_install = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=1,
        ),
    )
    assert stale_install.returncode == 0, stale_install.stderr
    stale_install_value = json.loads(stale_install.stdout)
    assert stale_install_value["status"] == "revalidation-required"
    assert stale_install_value["installGeneration"] == (
        int(layout["install_generation"]) + 1
    )
    assert activation.read_bytes() == original


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_concurrent_activation_cas_has_one_atomic_winner(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    command = _runner_command(
        runner,
        _activation_cas_arguments(layout, legacy),
    )
    environment = os.environ.copy()
    environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    environment.pop("COPILOT_PLUGIN_ROOT", None)
    processes = [
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
        )
        for _ in range(2)
    ]
    results = [process.communicate(timeout=30) for process in processes]
    successful = [
        json.loads(stdout)
        for process, (stdout, _) in zip(processes, results, strict=True)
        if process.returncode == 0
    ]
    assert any(value["status"] == "ready" for value in successful), results
    for process, (_, stderr) in zip(processes, results, strict=True):
        if process.returncode:
            assert "remained busy" in stderr, results
    if len(successful) == 2:
        assert sorted(value["status"] for value in successful) == [
            "ready",
            "revalidation-required",
        ]
    activation = (
        Path(layout["plugin_root"]) / "installation-activation.json"
    )
    receipt = json.loads(activation.read_text(encoding="utf-8"))
    assert receipt["generation"] == 1
    assert not list(Path(layout["durable"]).rglob("*.tmp-*"))
    assert not list(Path(layout["durable"]).rglob("*.claim-*"))
    assert not (
        Path(layout["durable"])
        / "marketplaces"
        / ".locks"
        / f"{layout['marketplace_id']}.genesis"
    ).exists()
    assert not (
        Path(layout["cell"]) / ".locks" / f"{PLUGIN_ID}.install.lock"
    ).exists()


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_foreign_windows_wsl_and_posix_activation_receipts_fail_closed(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    current = _environment()
    foreign_environments: list[_Environment] = [
        {
            "platform": "windows",
            "homeRealPath": r"C:\Users\example",
            "wslDistro": None,
        },
        {
            "platform": "posix",
            "homeRealPath": "/home/example",
            "wslDistro": None,
        },
        {
            "platform": "posix",
            "homeRealPath": "/home/example",
            "wslDistro": "ExampleDistro",
        },
    ]
    foreign_environments = [
        environment
        for environment in foreign_environments
        if environment != current
    ]
    if runner != "python" and not EXHAUSTIVE_ADAPTERS:
        foreign_environments = foreign_environments[:1]
    for environment in foreign_environments:
        _activation(layout, environment=environment)
        result = _run(
            runner,
            _cli_arguments(
                layout,
                legacy,
                action="status",
                policy_path=tmp_path / "missing-policy.json",
            ),
        )
        assert result.returncode == 0, result.stderr
        value = json.loads(result.stdout)
        assert value["status"] == "foreign-environment"
        assert value["actualMode"] is None
        assert value["runtimeRoot"] is None


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_activation_cas_never_overwrites_foreign_environment_receipt(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    foreign = {
        "platform": "windows",
        "homeRealPath": r"C:\Users\example",
        "wslDistro": None,
    }
    if foreign == _environment():
        foreign = {
            "platform": "posix",
            "homeRealPath": "/home/example",
            "wslDistro": "ExampleDistro",
        }
    activation = _activation(layout, environment=foreign)
    original = activation.read_bytes()
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=3,
        ),
    )
    assert result.returncode != 0
    assert "foreign environment" in result.stderr
    assert activation.read_bytes() == original


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
@pytest.mark.parametrize(
    "home_real_path",
    [r"\\", r"\\server", "//server/share"],
)
def test_activation_cas_never_overwrites_invalid_windows_network_path_receipt(
    tmp_path: Path, runner: str, home_real_path: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    activation = _activation(
        layout,
        environment={
            "platform": "windows",
            "homeRealPath": home_real_path,
            "wslDistro": None,
        },
    )
    original = activation.read_bytes()
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=3,
        ),
    )
    assert result.returncode != 0
    assert activation.read_bytes() == original


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_activation_cas_never_overwrites_malformed_receipt(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    activation = _activation(layout)
    receipt = json.loads(activation.read_text(encoding="utf-8"))
    receipt["schema"] = "example.invalid"
    _write_json(activation, receipt)
    original = activation.read_bytes()
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=3,
        ),
    )
    assert result.returncode != 0
    assert activation.read_bytes() == original


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
@pytest.mark.parametrize("receipt_name", ["namespace", "install"])
def test_activation_cas_requires_active_context_receipts(
    tmp_path: Path, runner: str, receipt_name: Literal["namespace", "install"],
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    receipt_path = Path(layout[receipt_name])
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["state"] = "removing"
    _write_json(receipt_path, receipt)
    result = _run(runner, _activation_cas_arguments(layout, legacy))
    assert result.returncode != 0
    assert "requires active namespace and install receipts" in result.stderr
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_activation_cas_refuses_generation_overflow_without_replacement(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    maximum = 9223372036854775807
    activation = _activation(layout, generation=maximum)
    original = activation.read_bytes()
    result = _run(
        runner,
        _activation_cas_arguments(
            layout,
            legacy,
            expected_activation_generation=maximum,
            mode="legacy",
            state="deactivated",
            disposition="restored",
        ),
    )
    assert result.returncode != 0
    assert "cannot be incremented" in result.stderr
    assert activation.read_bytes() == original


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
@pytest.mark.skipif(os.name == "nt", reason="WSL identity requires a POSIX host")
def test_activation_generation_and_environment_classification_match(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    policy = tmp_path / "missing-policy.json"
    _activation(layout, install_generation=1)
    stale = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert stale.returncode == 0, stale.stderr
    stale_value = json.loads(stale.stdout)
    assert stale_value["status"] == "revalidation-required"
    assert stale_value["actualMode"] == "namespaced"
    assert stale_value["runtimeRoot"] == str(Path(layout["plugin_root"]).resolve())

    foreign_environment = _environment()
    foreign_environment["wslDistro"] = "OtherDistro"
    _activation(layout, environment=foreign_environment)
    foreign = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert foreign.returncode == 0, foreign.stderr
    foreign_value = json.loads(foreign.stdout)
    assert foreign_value["status"] == "foreign-environment"
    assert foreign_value["actualMode"] is None
    assert foreign_value["runtimeRoot"] is None


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_deactivated_activation_pins_legacy_diagnostically(
    tmp_path: Path, runner: str
) -> None:
    layout = _cell_layout(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    activation = _activation(layout, mode="legacy", state="deactivated")
    policy = tmp_path / "missing-policy.json"
    status = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="status",
            policy_path=policy,
        ),
    )
    assert status.returncode == 0, status.stderr
    value = json.loads(status.stdout)
    assert value["status"] == "ready"
    assert value["actualMode"] == "legacy"
    assert value["runtimeRoot"] == str(legacy.resolve())
    assert value["activation"] == str(activation.resolve())

    allowed = _run(
        runner,
        _cli_arguments(
            layout,
            legacy,
            action="probe-legacy",
            policy_path=policy,
        ),
    )
    assert allowed.returncode == 0, allowed.stderr
    decision = json.loads(allowed.stdout)
    assert decision["allowMutation"] is True
    assert decision["probeReason"] == "legacy-active"


@pytest.mark.parametrize(
    "runner",
    ALL_RUNNERS,
)
def test_valid_other_cell_tombstone_blocks_legacy_probe(
    tmp_path: Path, runner: str
) -> None:
    current = _cell_layout(tmp_path, vector_index=0)
    destination = _cell_layout(tmp_path, vector_index=1)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    destination_activation = _activation(destination, generation=7)
    _write_json(
        legacy / ".installation-ownership.json",
        {
            "schema": "copilot-extensions.legacy-installation-ownership",
            "version": 1,
            "marketplaceId": destination["marketplace_id"],
            "pluginId": PLUGIN_ID,
            "activation": {
                "path": str(destination_activation.resolve()),
                "generation": 7,
            },
            "environment": _environment(),
            "transferredAt": "2026-01-01T00:00:00Z",
        },
    )
    result = _run(
        runner,
        _cli_arguments(
            current,
            legacy,
            action="probe-legacy",
            policy_path=tmp_path / "missing-policy.json",
        ),
    )
    assert result.returncode == 3, result.stderr
    value = json.loads(result.stdout)
    assert value["legacy"]["disposition"] == "owned-by-other-cell"
    assert value["allowMutation"] is False
    assert value["probeReason"] == "legacy-owned-by-other-cell"


def test_provenance_blocked_retains_trustworthy_plugin_id(tmp_path: Path) -> None:
    module = _load_module()
    profile = tmp_path / "profile"
    payload = tmp_path / "payload" / PLUGIN_ID
    legacy = tmp_path / "legacy"
    profile.mkdir()
    payload.mkdir(parents=True)
    legacy.mkdir()
    result = module.resolve_installation_mode(
        payload_root=payload,
        plugin_id=PLUGIN_ID,
        durable_home=tmp_path / "durable",
        legacy_root=legacy,
        os_profile=profile,
        platform="posix",
        environment={},
    )
    assert result["status"] == "provenance-blocked"
    assert result["marketplaceId"] is None
    assert result["pluginId"] == PLUGIN_ID
    assert result["desiredMode"] is None
    assert result["actualMode"] is None
    assert result["runtimeRoot"] is None


@pytest.mark.parametrize(
    "runner",
    REFERENCE_RUNNERS,
)
def test_provenance_blocked_cli_retains_plugin_id(
    tmp_path: Path, runner: str
) -> None:
    payload = tmp_path / "payload" / PLUGIN_ID
    legacy = tmp_path / "legacy"
    payload.mkdir(parents=True)
    legacy.mkdir()
    arguments = [
        "status",
        "--payload-root",
        str(payload),
        "--plugin-id",
        PLUGIN_ID,
        "--durable-home",
        str(tmp_path / "durable"),
        "--legacy-root",
        str(legacy),
        "--policy-path",
        str(tmp_path / "missing-policy.json"),
    ]
    result = _run(runner, arguments)
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value["status"] == "provenance-blocked"
    assert value["marketplaceId"] is None
    assert value["pluginId"] == PLUGIN_ID
    assert value["desiredMode"] is None
    assert value["actualMode"] is None
    assert value["runtimeRoot"] is None


def _bsd_userland_path(tmp_path: Path) -> str:
    """PATH that models a BSD userland's path-resolution gaps.

    macOS ships a ``realpath`` with no ``-m`` and a ``readlink -f`` that refuses
    a leaf which does not exist yet, so the shell adapter must canonicalize a
    not-yet-created path itself. Only those two invocations are made to fail;
    every other use of the tools still works, because the fallback legitimately
    relies on a plain one-level ``readlink`` to follow symlinks.
    """
    tool_dir = tmp_path / "bsd-bin"
    tool_dir.mkdir(parents=True, exist_ok=True)
    for name, rejected in (("realpath", "-m"), ("readlink", "-f")):
        real = shutil.which(name)
        if real is None:  # pragma: no cover - both exist on supported hosts
            pytest.skip(f"required POSIX tool is unavailable: {name}")
        stub = tool_dir / name
        stub.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            f'    [ "$arg" = "{rejected}" ] && exit 1\n'
            "done\n"
            f'exec "{real}" "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
    return os.pathsep.join([str(tool_dir), os.environ.get("PATH", "")])


def _status_arguments(tmp_path: Path, legacy: Path) -> list[str]:
    vector = _source_vector()
    payload = tmp_path / "payload" / PLUGIN_ID
    payload.mkdir(parents=True, exist_ok=True)
    return [
        "status",
        "--payload-root",
        str(payload),
        "--plugin-id",
        PLUGIN_ID,
        "--source-json",
        json.dumps(vector["descriptor"], separators=(",", ":")),
        "--marketplace-key",
        str(vector["marketplaceKey"]),
        "--durable-home",
        str(tmp_path / "durable"),
        "--legacy-root",
        str(legacy),
        "--policy-path",
        str(tmp_path / "missing-policy.json"),
    ]


STATUS_BASH_RUNNERS = (
    BASH,
    *((os.environ["INSTALLATION_CONTEXT_BASH32"],) if os.environ.get("INSTALLATION_CONTEXT_BASH32") else ()),
)


def _run_posix_status_on_bsd_userland(
    tmp_path: Path, legacy: Path, bash: str,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    environment.pop("COPILOT_PLUGIN_ROOT", None)
    environment["PATH"] = _bsd_userland_path(tmp_path)
    return subprocess.run(
        [bash, str(POSIX_SCRIPT), *_status_arguments(tmp_path, legacy)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        check=False,
    )


@pytest.mark.installation_context_smoke
@pytest.mark.skipif(os.name == "nt", reason="POSIX adapter only")
@pytest.mark.parametrize("bash", STATUS_BASH_RUNNERS)
def test_posix_status_resolves_when_userland_cannot_canonicalize_missing_paths(
    tmp_path: Path, bash: str,
) -> None:
    """Legacy mode derives a cell path that does not exist; canonicalizing it
    must not need GNU coreutils, or every payload invocation on macOS aborts."""
    if bash is None:
        pytest.skip("Bash runner is unavailable")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    result = _run_posix_status_on_bsd_userland(tmp_path, legacy, bash)
    assert result.returncode == 0, result.stderr
    assert "Cannot resolve path" not in result.stderr
    value = json.loads(result.stdout)
    assert value["marketplaceId"] == _source_vector()["marketplaceId"]
    assert value["actualMode"] == "legacy"
    assert value["runtimeRoot"] == str(legacy)


def _canonicalization_cases(root: Path) -> list[tuple[str, Path]]:
    """Build the shared corpus for the cross-adapter canonicalization table."""
    outside = root / "outside"
    allowed = root / "allowed"
    outside.mkdir()
    allowed.mkdir()
    (allowed / "link").symlink_to(outside, target_is_directory=True)
    (allowed / "dangling").symlink_to(outside / "never-created")
    (allowed / "relative").symlink_to(Path("..") / "outside")
    newline_target = root / "outside-with-newline\n"
    newline_target.mkdir()
    (allowed / "newline").symlink_to(newline_target, target_is_directory=True)
    return [
        # A '..' can pop back to a symlink that the walk had already stepped
        # past; it must still be followed.
        ("dotdot-reveals-symlink", allowed / "missing" / ".." / "link" / "child"),
        # A symlink is followed even when its target does not exist yet.
        ("dangling-symlink", allowed / "dangling" / "child"),
        ("relative-symlink", allowed / "relative" / "child"),
        ("symlink-leaf", allowed / "link"),
        ("plain-missing", allowed / "missing" / "leaf"),
        ("glob-metacharacter", allowed / "mi*sing" / "leaf"),
        ("dotdot-only", allowed / ".." / "outside" / "leaf"),
        # A symlink target may legally end in a newline; resolving it must not
        # quietly trim one, or containment compares a different path.
        ("newline-symlink-target", allowed / "newline" / "child"),
    ]


@pytest.mark.installation_context_smoke
@pytest.mark.skipif(os.name == "nt", reason="POSIX adapter only")
@pytest.mark.parametrize("bash", STATUS_BASH_RUNNERS)
def test_posix_missing_path_canonicalization_matches_the_reference_adapter(
    tmp_path: Path, bash: str,
) -> None:
    """The shell fallback must agree with the reference resolver, component for
    component.

    Hand-written expectations would only restate whatever the shell happens to
    do. The Python adapter's ``Path.resolve(strict=False)`` is the contract the
    adapters are required to share, so it is the oracle here: any divergence is
    a real parity break, and the symlink cases are exactly where a divergence
    lets a containment check accept a path that resolves somewhere else.
    """
    if bash is None:
        pytest.skip("Bash runner is unavailable")
    root = tmp_path / "corpus"
    root.mkdir()
    mismatches = []
    for name, candidate in _canonicalization_cases(root):
        expected = Path(candidate).resolve(strict=False)
        result = _run_posix_status_on_bsd_userland(
            tmp_path / f"case-{name}", candidate, bash,
        )
        if result.returncode != 0:
            mismatches.append(f"{name}: adapter failed: {result.stderr.strip()}")
            continue
        actual = json.loads(result.stdout)["runtimeRoot"]
        if actual != str(expected):
            mismatches.append(f"{name}: bash={actual!r} reference={str(expected)!r}")
    assert not mismatches, "canonicalization diverged from the reference:\n" + "\n".join(
        mismatches
    )


@pytest.mark.installation_context_smoke
@pytest.mark.skipif(os.name == "nt", reason="POSIX adapter only")
@pytest.mark.parametrize("bash", STATUS_BASH_RUNNERS)
def test_posix_missing_path_fallback_reports_a_symlink_loop(tmp_path: Path, bash: str) -> None:
    """A symlink cycle must be reported, not followed until the shell dies."""
    if bash is None:
        pytest.skip("Bash runner is unavailable")
    loop = tmp_path / "loop"
    loop.symlink_to(tmp_path / "loop")
    result = _run_posix_status_on_bsd_userland(tmp_path, loop / "child", bash)
    assert result.returncode != 0
    assert "Too many levels of symbolic links" in result.stderr
