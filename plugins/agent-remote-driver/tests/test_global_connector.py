"""Global application selections must agree with the CLI's effective activation."""

from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any

import pytest

import agent_remote_driver_app as application
from agent_remote_driver_app import global_connector, service_lifecycle


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _global(home: Path, generation: str = "first") -> Path:
    marketplace = home / "marketplace"
    root = marketplace / generation
    _write(root / "plugin.json", {"name": "agent-remote-driver"})
    _write(marketplace / ".github" / "plugin" / "marketplace.json", {
        "name": "selected", "plugins": [{"name": "agent-remote-driver", "source": generation}],
    })
    _write(home / "settings.json", {
        "enabledPlugins": {"agent-remote-driver@selected": True},
        "extraKnownMarketplaces": {
            "selected": {"source": {"source": "directory", "path": str(marketplace)}},
        },
    })
    return root.resolve()


def _launch(home: Path) -> Path:
    checkout = home / "launch-checkout"
    (checkout / ".git").mkdir(parents=True, exist_ok=True)
    (checkout / "src").mkdir(exist_ok=True)
    return checkout.resolve()


def _environment(home: Path, root: Path) -> dict[str, str]:
    return {
        "COPILOT_HOME": str(home),
        "COPILOT_DRIVER_NATIVE_CONNECTOR": json.dumps({
            "contract": "driver-global-v1", "driverPluginRoot": str(root),
            "cwd": str(_launch(home) / "src"),
        }),
    }


def test_selected_global_root_uses_the_cli_home_and_retained_generation(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    assert global_connector.selected_global_root(home) == root
    environment = _environment(home, root)
    global_connector.require_selected_global(environment)
    assert _global(home, "second") != root
    with pytest.raises(ValueError, match="original selected generation"):
        global_connector.require_selected_global(environment)


@pytest.mark.parametrize("override", [
    {"enabledPlugins": {"agent-remote-driver@selected": False}},
    {"enabledPlugins": "invalid"},
    {"enabledPlugins": {"agent-remote-driver@another": True}},
])
def test_uncertain_disabled_or_duplicate_global_selection_refuses(
    tmp_path: Path, override: object,
) -> None:
    root = _global(tmp_path)
    _write(tmp_path / "settings.local.json", override)
    with pytest.raises(ValueError, match="Global Driver activation"):
        global_connector.require_selected_global(_environment(tmp_path, root))


@pytest.mark.parametrize("override", [
    {"enabledPlugins": {"agent-remote-driver@selected": False}},
    {"enabledPlugins": "invalid"},
])
def test_launch_subdirectory_applies_checkout_override(
    tmp_path: Path, override: object,
) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    environment = _environment(home, root)
    global_connector.require_selected_global(environment)
    _write(_launch(home) / ".github" / "copilot" / "settings.local.json", override)
    with pytest.raises(ValueError, match="Global Driver activation"):
        global_connector.require_selected_global(environment)


@pytest.mark.parametrize("definition", [
    "elsewhere", {"source": "directory"},
])
def test_checkout_marketplace_override_refuses(tmp_path: Path, definition: object) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    environment = _environment(home, root)
    if definition == "elsewhere":
        other = _global(tmp_path / "other-state", "other")
        definition = {"source": {"source": "directory", "path": str(other.parent)}}
    _write(_launch(home) / ".github" / "copilot" / "settings.json", {
        "extraKnownMarketplaces": {"selected": definition},
    })
    with pytest.raises(ValueError, match="Global Driver activation"):
        global_connector.require_selected_global(environment)


def test_symlinked_launch_subdirectory_applies_checkout_override(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(_launch(home) / "src", target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    environment = _environment(home, root)
    selection = json.loads(environment["COPILOT_DRIVER_NATIVE_CONNECTOR"])
    selection["cwd"] = str(alias)
    environment["COPILOT_DRIVER_NATIVE_CONNECTOR"] = json.dumps(selection)
    global_connector.require_selected_global(environment)
    _write(_launch(home) / ".github" / "copilot" / "settings.local.json", {
        "enabledPlugins": {"agent-remote-driver@selected": False},
    })
    with pytest.raises(ValueError, match="Global Driver activation"):
        global_connector.require_selected_global(environment)


def test_installed_driver_without_marketplace_declaration_is_accepted(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    root = home / "installed-plugins" / "catalog" / "agent-remote-driver"
    _write(root / "plugin.json", {"name": "agent-remote-driver"})
    _write(home / "settings.json", {"enabledPlugins": {"agent-remote-driver@catalog": True}})
    global_connector.require_selected_global(_environment(home, root.resolve()))


@pytest.mark.parametrize("checkout_settings", ["enabled", "same-marketplace"])
def test_same_source_checkout_selection_is_accepted(
    tmp_path: Path, checkout_settings: str,
) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    installed = home / "installed-plugins" / "selected" / "agent-remote-driver"
    _write(installed / "plugin.json", {"name": "agent-remote-driver"})
    settings: dict[str, object] = {"enabledPlugins": {"agent-remote-driver@selected": True}}
    if checkout_settings == "same-marketplace":
        settings["extraKnownMarketplaces"] = {
            "selected": {"source": {"source": "directory", "path": str(root.parent)}},
        }
    _write(_launch(home) / ".github" / "copilot" / "settings.json", settings)
    global_connector.require_selected_global(_environment(home, root))


@pytest.mark.parametrize("change", ["disabled", "competing", "disabled-checkout-enabled"])
def test_settings_change_between_reads_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    import plugin_activation

    home = tmp_path / "cli-state"
    root = _global(home)
    environment = _environment(home, root)
    if change == "disabled-checkout-enabled":
        # The checkout's own enablement of the same source must not mask global loss.
        installed = home / "installed-plugins" / "selected" / "agent-remote-driver"
        _write(installed / "plugin.json", {"name": "agent-remote-driver"})
        _write(_launch(home) / ".github" / "copilot" / "settings.json", {
            "enabledPlugins": {"agent-remote-driver@selected": True},
        })
        global_connector.require_selected_global(environment)
    original = plugin_activation.current_declarations

    def changed(**arguments: Any) -> Any:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
        selected = settings["extraKnownMarketplaces"]["selected"]
        if change.startswith("disabled"):
            settings["enabledPlugins"] = {"agent-remote-driver@selected": False}
        else:
            settings["enabledPlugins"]["agent-remote-driver@another"] = True
            settings["extraKnownMarketplaces"]["another"] = selected
        _write(home / "settings.json", settings)
        return original(**arguments)

    monkeypatch.setattr(plugin_activation, "current_declarations", changed)
    with pytest.raises(ValueError, match="changed between settings reads"):
        global_connector.require_selected_global(environment)


@pytest.mark.parametrize("spelling", ["home-relative", "relative"])
def test_unnormalized_cli_home_is_read_as_one_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str,
) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    environment = _environment(home, root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    environment["COPILOT_HOME"] = "~/cli-state" if spelling == "home-relative" else "cli-state"
    global_connector.require_selected_global(environment)


def test_launch_directory_outside_a_checkout_ignores_its_settings(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    outside = tmp_path / "outside"
    _write(outside / ".github" / "copilot" / "settings.json", {
        "enabledPlugins": {"agent-remote-driver@selected": False},
    })
    environment = _environment(home, root)
    selection = json.loads(environment["COPILOT_DRIVER_NATIVE_CONNECTOR"])
    selection["cwd"] = str(outside)
    environment["COPILOT_DRIVER_NATIVE_CONNECTOR"] = json.dumps(selection)
    global_connector.require_selected_global(environment)


def test_relative_original_plugin_root_refuses(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    _global(home)
    environment = _environment(home, Path("marketplace") / "first")
    with pytest.raises(ValueError, match="absolute original plugin root"):
        global_connector.require_selected_global(environment)


def test_missing_launch_directory_refuses(tmp_path: Path) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    environment = _environment(home, root)
    selection = json.loads(environment["COPILOT_DRIVER_NATIVE_CONNECTOR"])
    selection["cwd"] = str(tmp_path / "absent")
    environment["COPILOT_DRIVER_NATIVE_CONNECTOR"] = json.dumps(selection)
    with pytest.raises(ValueError, match="existing launch directory"):
        global_connector.require_selected_global(environment)


def test_application_checks_activation_before_forwarding_to_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "cli-state"
    root = _global(home)
    for key, value in _environment(home, root).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(service_lifecycle, "retain_host_runtime", nullcontext)
    observed: list[list[str]] = []

    def host_main(args: list[str]) -> int:
        observed.append(args)
        return 0

    monkeypatch.setattr(application, "host_main", host_main)
    arguments = ["--mode", "headed", "--", "copilot", "--session-id", "original"]
    assert application.main(arguments) == 0
    assert observed == [arguments]
    _write(home / "settings.local.json", {
        "enabledPlugins": {"agent-remote-driver@selected": False},
    })
    with pytest.raises(ValueError, match="Global Driver activation"):
        application.main(arguments)
    assert observed == [arguments]


def test_legacy_or_unselected_application_does_not_resolve_global_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_args: object) -> Path:
        pytest.fail("Legacy execution must not acquire a new global prerequisite")

    monkeypatch.setattr(global_connector, "selected_global_root", forbidden)
    global_connector.require_selected_global({})
    global_connector.require_selected_global({
        "COPILOT_DRIVER_NATIVE_CONNECTOR": json.dumps({"contract": "driver-native-v1"}),
    })
    global_connector.require_selected_global({"COPILOT_DRIVER_NATIVE_CONNECTOR": "malformed"})
