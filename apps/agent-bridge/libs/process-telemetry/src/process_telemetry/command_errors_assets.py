"""Build-time native support locator; no interpreter is needed by its consumers."""
from __future__ import annotations

from importlib.resources import files
from pathlib import Path


def native_powershell_support() -> dict[str, object]:
    """Describe usable files in this selected runtime without staging assets.

    Zip resources and incomplete providers are unavailable; callers must retain
    their existing behavior rather than provisioning a replacement runtime.
    """
    native = files("process_telemetry").joinpath("native").joinpath("command-errors.ps1")
    permissions = files("agent_procutil").joinpath("private_paths.ps1")
    if not isinstance(native, Path) or not isinstance(permissions, Path):
        return {"version": 1, "available": False}
    if not native.is_file() or not permissions.is_file():
        return {"version": 1, "available": False}
    return {
        "version": 1, "available": True,
        "powershell": str(native.resolve()), "permissions": str(permissions.resolve()),
    }


def native_support_files() -> dict[str, bytes]:
    """Return a relocatable closure from the installed, caller-selected provider.

    Generators materialize these exact named files together in their owned
    versioned assets directory and embed absolute helper paths in their stubs.
    This lookup never searches plugin installations or provisions a runtime.
    """
    native = files("process_telemetry").joinpath("native")
    procutil = files("agent_procutil")
    return {
        **{name: native.joinpath(name).read_bytes() for name in (
            "command-errors.sh", "command-errors.ps1", "command-causes.tsv",
        )},
        **{name.replace("_", "-"): procutil.joinpath(name).read_bytes() for name in (
            "private_paths.sh", "private_paths.ps1",
        )},
    }
