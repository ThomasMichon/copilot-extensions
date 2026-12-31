"""Direct coverage for the claim-provider drop-in registry."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from dropin_registry import EntryDecision, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin

from agent_worktrees import claim_providers as cp


def _active_report(source: str, root):
    active = ActivePlugin(
        source=source,
        name=source.split("@", 1)[0],
        marketplace=source.split("@", 1)[1],
        root=root.resolve(),
        scopes=("global",),
    )
    return ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={source: EntryDecision.active(active)},
    )


def _write_manifest(plugin_root, namespace: str, **fields):
    path = plugin_root / "claim-providers" / f"{namespace}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": 1, "namespace": namespace, **fields}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_binstub(plugin_root, name: str, *, script: str = "print('{}')"):
    suffix = ".cmd" if os.name == "nt" else ""
    binstub = plugin_root / "bin" / f"{name}{suffix}"
    binstub.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        binstub.write_text(f"@echo off\r\n{script}\r\n")
    else:
        binstub.write_text(f"#!/bin/sh\n{script}\n")
        binstub.chmod(0o755)
    return binstub


def _installed_plugins_tree(tmp_path, plugin: str, marketplace: str = "copilot-extensions"):
    root = tmp_path / "installed-plugins" / marketplace / plugin
    root.mkdir(parents=True)
    return root, tmp_path / "installed-plugins"


# --- parse_manifest -----------------------------------------------------


def test_parse_manifest_requires_schema_version_1():
    with pytest.raises(cp.ManifestError, match="schema_version"):
        cp.parse_manifest({"namespace": "codespace", "status_command": ["x"]})


def test_parse_manifest_rejects_boolean_schema_version():
    """Regression: bool is a subclass of int in Python, so
    `schema_version: true` == 1 would otherwise silently pass."""
    with pytest.raises(cp.ManifestError, match="schema_version"):
        cp.parse_manifest({"schema_version": True, "namespace": "codespace", "status_command": ["x"]})


def test_parse_manifest_rejects_a_float_schema_version():
    """Regression: JSON 1.0 decodes to a Python float, which compares
    equal to the integer 1 but is not one -- the manifest contract
    requires the integer 1 specifically."""
    with pytest.raises(cp.ManifestError, match="schema_version"):
        cp.parse_manifest({"schema_version": 1.0, "namespace": "codespace", "status_command": ["x"]})


def test_parse_manifest_rejects_a_nul_byte_in_a_command_component():
    """Regression: an embedded NUL previously reached _payload_command's
    Path.is_file(), which can raise ValueError -- a class scan_directory's
    own OSError-only catch does not convert to a finding, breaking the
    documented never-raises discovery boundary."""
    with pytest.raises(cp.ManifestError, match="status_command"):
        cp.parse_manifest({"schema_version": 1, "namespace": "codespace", "status_command": ["agent-codespaces\x00"]})
    with pytest.raises(cp.ManifestError, match="status_command"):
        cp.parse_manifest(
            {"schema_version": 1, "namespace": "codespace", "status_command": ["agent-codespaces", "claim-status\x00"]}
        )


def test_parse_manifest_requires_at_least_one_command():
    with pytest.raises(cp.ManifestError, match="status_command"):
        cp.parse_manifest({"schema_version": 1, "namespace": "codespace"})


def test_parse_manifest_accepts_status_only():
    manifest = cp.parse_manifest(
        {"schema_version": 1, "namespace": "codespace:", "status_command": ["agent-codespaces"]}
    )
    assert manifest.namespace == "codespace"
    assert manifest.status_command == ("agent-codespaces",)
    assert manifest.reclaim_command is None


def test_parse_manifest_rejects_a_namespace_that_is_only_a_colon():
    with pytest.raises(cp.ManifestError, match="namespace"):
        cp.parse_manifest({"schema_version": 1, "namespace": ":", "status_command": ["x"]})


def test_parse_manifest_rejects_a_namespace_with_unsafe_characters():
    """Regression: a manifest namespace was previously only checked for
    non-emptiness, so e.g. "foo&bar" or "foo:bar" would be accepted as
    active yet could never actually be selected by split_namespaced_ref's
    own (stricter) validation -- silently degrading every claim in that
    namespace as if no provider were registered at all, rather than
    reporting the manifest itself as invalid."""
    with pytest.raises(cp.ManifestError, match="namespace"):
        cp.parse_manifest({"schema_version": 1, "namespace": "foo&bar", "status_command": ["x"]})
    with pytest.raises(cp.ManifestError, match="namespace"):
        cp.parse_manifest({"schema_version": 1, "namespace": "foo:bar", "status_command": ["x"]})
    with pytest.raises(cp.ManifestError, match="namespace"):
        cp.parse_manifest({"schema_version": 1, "namespace": "-leadingdash", "status_command": ["x"]})


# --- discover_claim_providers --------------------------------------------


def test_discovers_an_active_provider_and_resolves_its_payload_local_binstub(tmp_path):
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    _write_binstub(plugin_root, "agent-codespaces")
    _write_manifest(
        plugin_root, "codespace",
        status_command=["agent-codespaces"], reclaim_command=["agent-codespaces"],
    )
    source = "agent-codespaces@copilot-extensions"

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: _active_report(source, plugin_root)  # type: ignore[assignment]
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert set(providers) == {"codespace"}
    provider = providers["codespace"]
    assert provider.plugin == source
    assert provider.status_command[0].endswith(("agent-codespaces", "agent-codespaces.cmd"))
    assert findings == ()


def test_absent_plugins_root_yields_nothing_and_never_raises(tmp_path):
    providers, findings = cp.discover_claim_providers(tmp_path / "does-not-exist")
    assert providers == {}
    assert findings == ()


def test_malformed_manifest_is_skipped_with_a_finding(tmp_path):
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    path = plugin_root / "claim-providers" / "codespace.json"
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: _active_report(  # type: ignore[assignment]
        "agent-codespaces@copilot-extensions", plugin_root
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert providers == {}
    assert len(findings) == 1
    assert findings[0].reason == "invalid-entry"


def test_inactive_plugin_degrades_to_no_provider(tmp_path):
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    _write_binstub(plugin_root, "agent-codespaces")
    _write_manifest(plugin_root, "codespace", status_command=["agent-codespaces"])

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    # No decision recorded for this source at all -- plugin is simply not enabled.
    mod.resolve_active_plugins = lambda: ActivationReport(  # type: ignore[assignment]
        authority=ScanAuthority.COMPLETE, decisions={}
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert providers == {}
    assert findings[0].reason == "not-enabled"


def test_missing_payload_binstub_degrades_to_missing_target(tmp_path):
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    # No binstub written -- manifest declares a command that doesn't exist.
    _write_manifest(plugin_root, "codespace", status_command=["agent-codespaces"])

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: _active_report(  # type: ignore[assignment]
        "agent-codespaces@copilot-extensions", plugin_root
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert providers == {}
    assert findings[0].reason == "missing-target"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs elevation on Windows")
def test_symlinked_binstub_degrades_to_target_unusable(tmp_path):
    """A manifest that points bin/<command> at a symlink (potentially
    escaping the identity-verified plugin root) must be rejected outright,
    never resolved-through -- regression for the pre-resolve lstat check."""
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    outside_target = tmp_path / "outside-the-plugin-root.sh"
    outside_target.write_text("#!/bin/sh\nexit 0\n")
    outside_target.chmod(0o755)
    bin_dir = plugin_root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "agent-codespaces").symlink_to(outside_target)
    _write_manifest(plugin_root, "codespace", status_command=["agent-codespaces"])

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: _active_report(  # type: ignore[assignment]
        "agent-codespaces@copilot-extensions", plugin_root
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert providers == {}
    assert findings[0].reason == "target-unusable"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs elevation on Windows")
def test_symlinked_bin_directory_degrades_to_target_unusable(tmp_path):
    """Regression: even when bin/<command> itself is an ordinary regular
    file (passes the pre-resolve lstat check), an ANCESTOR directory (here
    bin/ itself) being a symlink must still be caught by the post-resolve
    containment check -- resolve() would otherwise silently escape the
    identity-verified plugin root through the symlinked directory."""
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    outside_bin = tmp_path / "outside-bin"
    outside_bin.mkdir()
    real_command = outside_bin / "agent-codespaces"
    real_command.write_text("#!/bin/sh\nexit 0\n")
    real_command.chmod(0o755)
    (plugin_root / "bin").symlink_to(outside_bin, target_is_directory=True)
    _write_manifest(plugin_root, "codespace", status_command=["agent-codespaces"])

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: _active_report(  # type: ignore[assignment]
        "agent-codespaces@copilot-extensions", plugin_root
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    assert providers == {}
    assert findings[0].reason == "target-unusable"


def test_resolve_command_rejects_cmd_metacharacter_in_a_batch_path(tmp_path, monkeypatch):
    """Regression: cmd.exe's own lexer treats & | < > ^ % " as
    structurally significant regardless of any quoting subprocess itself
    applies when building the actual CreateProcess command line -- a
    resolved .cmd path containing one of these characters must be refused
    outright rather than ever routed through cmd.exe /c."""
    monkeypatch.setattr(cp.os, "name", "nt")
    plugin_root = tmp_path / "agent-codespaces & evil"
    bin_dir = plugin_root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "agent-codespaces.cmd").write_text("@exit /b 0\r\n")

    with pytest.raises(cp.TargetUnusableError, match="metacharacter"):
        cp._resolve_command(("agent-codespaces",), root=plugin_root)


def test_resolve_command_accepts_a_batch_path_with_no_metacharacters(tmp_path, monkeypatch):
    monkeypatch.setattr(cp.os, "name", "nt")
    plugin_root = tmp_path / "agent-codespaces"
    bin_dir = plugin_root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "agent-codespaces.cmd").write_text("@exit /b 0\r\n")

    resolved = cp._resolve_command(("agent-codespaces",), root=plugin_root)
    assert resolved[0].endswith("agent-codespaces.cmd")


def test_resolve_command_rejects_exclamation_mark_in_a_batch_path(tmp_path, monkeypatch):
    """Regression: this call site never disables delayed variable
    expansion, under which cmd.exe treats "!" as significant too --
    omitting it from the metacharacter check would leave a real gap in
    the fail-closed path validation."""
    monkeypatch.setattr(cp.os, "name", "nt")
    plugin_root = tmp_path / "agent-codespaces!evil"
    bin_dir = plugin_root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "agent-codespaces.cmd").write_text("@exit /b 0\r\n")

    with pytest.raises(cp.TargetUnusableError, match="metacharacter"):
        cp._resolve_command(("agent-codespaces",), root=plugin_root)


def test_resolve_command_rejects_a_powershell_script_on_windows(tmp_path, monkeypatch):
    """Regression: _windows_batch_argv only wraps .cmd/.bat through
    cmd.exe -- a manifest declaring a bare .ps1 target would otherwise be
    admitted as an active, resolvable command, then fail at invocation
    time since CreateProcess cannot execute a PowerShell script directly
    either. Mirrors picker_support.pivot_targets._resolve_command's own
    .ps1 rejection."""
    monkeypatch.setattr(cp.os, "name", "nt")
    plugin_root = tmp_path / "agent-codespaces"
    bin_dir = plugin_root / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "foo.ps1").write_text("exit 0\r\n")

    with pytest.raises(cp.TargetUnusableError, match="PowerShell"):
        cp._resolve_command(("foo.ps1",), root=plugin_root)


def test_duplicate_namespace_keeps_first_and_records_a_finding(tmp_path):
    root_a, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    root_b, _ = _installed_plugins_tree(tmp_path, "agent-containers")
    _write_binstub(root_a, "agent-codespaces")
    _write_binstub(root_b, "agent-containers")
    _write_manifest(root_a, "codespace", status_command=["agent-codespaces"])
    _write_manifest(root_b, "codespace", status_command=["agent-containers"])

    import agent_worktrees.claim_providers as mod
    real_resolver = mod.resolve_active_plugins
    mod.resolve_active_plugins = lambda: ActivationReport(  # type: ignore[assignment]
        authority=ScanAuthority.COMPLETE,
        decisions={
            "agent-codespaces@copilot-extensions": EntryDecision.active(
                ActivePlugin(
                    source="agent-codespaces@copilot-extensions", name="agent-codespaces",
                    marketplace="copilot-extensions", root=root_a.resolve(), scopes=("global",),
                )
            ),
            "agent-containers@copilot-extensions": EntryDecision.active(
                ActivePlugin(
                    source="agent-containers@copilot-extensions", name="agent-containers",
                    marketplace="copilot-extensions", root=root_b.resolve(), scopes=("global",),
                )
            ),
        },
    )
    try:
        providers, findings = cp.discover_claim_providers(plugins_root)
    finally:
        mod.resolve_active_plugins = real_resolver

    # Deterministic sorted-plugin-path order: agent-codespaces < agent-containers.
    assert set(providers) == {"codespace"}
    assert providers["codespace"].plugin == "agent-codespaces@copilot-extensions"
    assert any(f.reason == "duplicate" for f in findings)


# --- split_namespaced_ref -------------------------------------------------


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("codespace:my-box-1", ("codespace", "my-box-1")),
        ("dispatch-task:abc123", ("dispatch-task", "abc123")),
        ("legacy-unnamespaced-ref", None),
        ("codespace:", None),
        (":my-box-1", None),
        # Regression: cmd.exe metacharacters (and other shell-significant
        # characters) in either half must be rejected outright, not passed
        # through to a callback command line.
        ("codespace:foo&whoami", None),
        ("codespace:foo|whoami", None),
        ("codespace:foo;rm -rf", None),
        ("codespace:foo`id`", None),
        ("codespace:foo$(id)", None),
        ("codespace:foo^whoami", None),
        ("codespace:foo%PATH%", None),
        ('codespace:foo"bar', None),
        ("codespace:foo bar", None),
        # Regression: a leading dash could be parsed as an option/flag by
        # a callback's own CLI argument parser instead of a positional
        # ref -- most notably "--apply" itself, which resolve_claim_reclaim
        # would otherwise append literally before its own optional
        # "--apply" flag.
        ("codespace:--apply", None),
        ("codespace:-x", None),
        ("-codespace:my-box-1", None),
    ],
)
def test_split_namespaced_ref(ref, expected):
    assert cp.split_namespaced_ref(ref) == expected


# --- resolve_claim_status / resolve_claim_reclaim -------------------------


def test_resolve_claim_status_degrades_when_no_provider_registered(tmp_path):
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path / "empty")
    assert result == {
        "available": False,
        "reason": "no claim provider registered for namespace 'codespace:'",
    }


def test_resolve_claim_status_degrades_on_unnamespaced_ref(tmp_path):
    result = cp.resolve_claim_status("legacy-ref", plugins_root=tmp_path)
    assert result == {"available": False, "reason": "ref has no namespace prefix, or contains unsafe characters"}


def test_resolve_claim_status_invokes_the_callback_and_parses_json(tmp_path, monkeypatch):
    plugin_root, plugins_root = _installed_plugins_tree(tmp_path, "agent-codespaces")
    _write_binstub(plugin_root, "agent-codespaces")
    _write_manifest(plugin_root, "codespace", status_command=["agent-codespaces"])

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(plugin_root.resolve()),
            status_command=("python", "-c", "import json,sys;print(json.dumps({'exists': True, 'state': 'running'}))"),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=plugins_root)
    assert result == {"available": True, "exists": True, "state": "running"}


def test_restart_policy_opt_in_uses_registered_arguments_and_never_retries(tmp_path, monkeypatch):
    seen = []
    provider = cp.ClaimProviderManifest(
        namespace="dispatch-local-task", plugin="agent-dispatch@copilot-extensions",
        plugin_root=str(tmp_path), status_command=("agent-dispatch", "--local"),
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )
    monkeypatch.setattr(cp, "discover_claim_providers", lambda _: ({"dispatch-local-task": provider}, ()))

    def callback(*args, **kwargs):
        seen.append(kwargs)
        return None  # An older callback cannot satisfy the opt-in protocol.

    monkeypatch.setattr(cp, "_run_callback", callback)
    result = cp.resolve_claim_status(
        "dispatch-local-task:task-1", native_restart_policy=True, timeout=2,
    )
    assert result["available"] is False
    assert len(seen) == 1
    assert seen[0]["callback_args"] == ("claim-status", "task-1", "--native-restart-policy")
    assert seen[0]["legacy_command"] == (
        "agent-dispatch", "--local", "claim-status", "task-1", "--native-restart-policy",
    )
    assert seen[0]["timeout"] == 2


def test_restart_policy_refuses_unguarded_old_payload_before_any_process(tmp_path, monkeypatch):
    provider = cp.ClaimProviderManifest(
        namespace="dispatch-local-task", plugin="agent-dispatch@copilot-extensions",
        plugin_root=str(tmp_path), status_command=("agent-dispatch", "--local"),
    )
    monkeypatch.setattr(cp, "discover_claim_providers", lambda _: ({"dispatch-local-task": provider}, ()))
    monkeypatch.setattr(cp, "_run_callback", lambda *a, **kw: pytest.fail("unprotected bootstrap"))
    assert cp.resolve_claim_status(
        "dispatch-local-task:task-1", native_restart_policy=True,
    )["available"] is False


def test_restart_policy_peer_launch_preserves_explicit_writer_and_flag(tmp_path, monkeypatch):
    seen = []
    provider = cp.ClaimProviderManifest(
        namespace="dispatch-central-task", plugin="agent-dispatch@copilot-extensions",
        plugin_root=str(tmp_path), status_command=("agent-dispatch", "--shared"),
        no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
    )
    monkeypatch.setattr(cp, "discover_claim_providers", lambda _: ({"dispatch-central-task": provider}, ()))
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: True)

    def run(peer, *args, **kwargs):
        seen.append((peer, args))
        return subprocess.CompletedProcess([], 0, '{"exists": false}', "")

    monkeypatch.setattr(cp.peer_launch_adapter, "run", run)
    result = cp.resolve_claim_status("dispatch-central-task:task-1", native_restart_policy=True)
    assert result == {"available": True, "exists": False}
    assert seen == [(
        "agent-dispatch", ("--shared", "claim-status", "task-1", "--native-restart-policy"),
    )]


def test_resolve_claim_status_envelope_available_wins_over_callback_supplied_key(tmp_path, monkeypatch):
    """Regression: a provider that happens to emit its own "available" key
    must never be able to shadow the envelope's own True/False verdict."""
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=(
                "python", "-c",
                "import json;print(json.dumps({'exists': True, 'available': False}))",
            ),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result == {"available": True, "exists": True}


def test_resolve_claim_status_degrades_when_required_field_missing(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("python", "-c", "import json;print(json.dumps({'state': 'running'}))"),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False
    assert "callback failed" in result["reason"]


def test_resolve_claim_status_degrades_when_required_field_wrong_type(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("python", "-c", "import json;print(json.dumps({'exists': 'yes'}))"),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False


def test_resolve_claim_status_degrades_when_optional_field_wrong_type(tmp_path, monkeypatch):
    """Regression: "state"/"detail" are documented as optional STRINGS --
    a wrong-typed value (e.g. an object) must not be silently passed
    through as if the result were well-shaped."""
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("python", "-c", "import json;print(json.dumps({'exists': True, 'state': {}}))"),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False


def test_resolve_claim_status_degrades_when_callback_exits_nonzero(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("python", "-c", "import sys;sys.exit(1)"),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False
    assert "claim-status callback failed" in result["reason"]


def test_resolve_claim_reclaim_passes_apply_flag(tmp_path, monkeypatch):
    captured = {}

    def fake_run_callback(provider, *, callback_args, legacy_command, timeout, required_bool_field, cwd=None, kind="status"):
        captured["provider"] = provider.plugin
        captured["callback_args"] = callback_args
        captured["legacy_command"] = legacy_command
        captured["kind"] = kind
        return {"reclaimed": True}

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    monkeypatch.setattr(cp, "_run_callback", fake_run_callback)
    result = cp.resolve_claim_reclaim("codespace:my-box-1", apply=True, plugins_root=tmp_path)
    assert result == {"available": True, "reclaimed": True}
    assert captured == {
        "provider": "agent-codespaces@copilot-extensions",
        "callback_args": ("claim-reclaim", "my-box-1", "--apply"),
        "legacy_command": ("agent-codespaces", "claim-reclaim", "my-box-1", "--apply"),
        "kind": "reclaim",
    }


def test_resolve_claim_reclaim_rejects_a_leading_dash_identifier_in_dry_run(tmp_path, monkeypatch):
    """Regression: a ref like "codespace:--apply" must never reach the
    callback command line at all -- previously it would append a literal
    "--apply" identifier BEFORE the real conditional --apply flag,
    letting caller-controlled input make a dry-run call
    (apply=False) still emit "claim-reclaim --apply", indistinguishable
    from the genuine flag to the callback's own CLI parser."""
    captured = {}

    def fake_run_callback(command, *, timeout, required_bool_field):
        captured["command"] = command
        return {"reclaimed": True}

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    monkeypatch.setattr(cp, "_run_callback", fake_run_callback)
    result = cp.resolve_claim_reclaim("codespace:--apply", apply=False, plugins_root=tmp_path)
    assert result["available"] is False
    assert "command" not in captured  # the callback must never have been invoked at all


def test_resolve_claim_reclaim_omits_apply_flag_in_dry_run(tmp_path, monkeypatch):
    captured = {}

    def fake_run_callback(provider, *, callback_args, legacy_command, timeout, required_bool_field, cwd=None, kind="status"):
        captured["provider"] = provider.plugin
        captured["callback_args"] = callback_args
        captured["legacy_command"] = legacy_command
        captured["kind"] = kind
        return {"reclaimed": True, "detail": "would delete"}

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    monkeypatch.setattr(cp, "_run_callback", fake_run_callback)
    result = cp.resolve_claim_reclaim("codespace:my-box-1", apply=False, plugins_root=tmp_path)
    assert result == {"available": True, "reclaimed": True, "detail": "would delete"}
    assert captured == {
        "provider": "agent-codespaces@copilot-extensions",
        "callback_args": ("claim-reclaim", "my-box-1"),
        "legacy_command": ("agent-codespaces", "claim-reclaim", "my-box-1"),
        "kind": "reclaim",
    }


def test_resolve_claim_reclaim_degrades_when_no_reclaim_command_declared(tmp_path, monkeypatch):
    """Regression: a provider that exists but only declares status_command
    must be distinguished from an absent provider entirely -- the reason
    must name the actual configuration gap, not falsely claim no provider
    is registered at all."""
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_reclaim("codespace:my-box-1", apply=True, plugins_root=tmp_path)
    assert result["available"] is False
    assert "no claim provider registered" not in result["reason"]
    assert "declares no reclaim_command" in result["reason"]


def test_resolve_claim_status_degrades_when_no_status_command_declared(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False
    assert "no claim provider registered" not in result["reason"]
    assert "declares no status_command" in result["reason"]


# --- _windows_batch_argv --------------------------------------------------


def test_windows_batch_argv_routes_cmd_shims_through_comspec(monkeypatch):
    """Regression: CreateProcess (what subprocess.run(shell=False) uses)
    cannot execute a .cmd file directly -- every real Windows claim-provider
    callback would otherwise fail to launch. Exercised on any platform by
    forcing os.name to "nt", since the routing logic itself is pure.

    Literal CALL protects a quoted path from /s /c outer-quote stripping.
    Each argument stays separate rather than double-quoting a composite."""
    monkeypatch.setattr(cp.os, "name", "nt")
    monkeypatch.setenv("ComSpec", r"C:\Windows\System32\cmd.exe")
    argv = cp._windows_batch_argv(("C:\\plugins\\agent-codespaces\\bin\\agent-codespaces.cmd", "claim-status", "my box"))
    assert argv == [
        r"C:\Windows\System32\cmd.exe",
        "/d", "/s", "/c", "call",
        "C:\\plugins\\agent-codespaces\\bin\\agent-codespaces.cmd",
        "claim-status",
        "my box",
    ]


def test_windows_batch_argv_leaves_non_batch_commands_untouched(monkeypatch):
    monkeypatch.setattr(cp.os, "name", "nt")
    command = ("C:\\plugins\\agent-codespaces\\bin\\agent-codespaces.exe", "claim-status", "ref")
    assert cp._windows_batch_argv(command) == list(command)


def test_windows_batch_argv_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(cp.os, "name", "posix")
    command = ("/opt/plugin/bin/agent-codespaces.cmd", "claim-status", "ref")
    assert cp._windows_batch_argv(command) == list(command)


# --- is_safe_argument / resolve_provider_argv / build_provider_argv --------


@pytest.mark.parametrize("value", ["cs-a", "wt-abc", "operator-book2", "a.b_c/d", "123"])
def test_is_safe_argument_accepts_ordinary_identifiers(value):
    assert cp.is_safe_argument(value) is True


@pytest.mark.parametrize("value", ["cs-x&whoami", "a|b", "a>b", "a<b", "a^b", 'a"b', "a!b", "-x"])
def test_is_safe_argument_rejects_metacharacters_and_leading_dash(value):
    assert cp.is_safe_argument(value) is False


def test_is_safe_argument_rejects_trailing_newline():
    """Python's bare `$` matches immediately before a single trailing
    newline at the end of the string, unlike a strict `\\Z` end-of-string
    anchor -- a value with a trailing control character must never pass
    validation just because it looks safe up to that point."""
    assert cp.is_safe_argument("cs-a\n") is False
    assert cp.is_safe_argument("cs-a\r\n") is False
    assert cp.is_safe_argument("cs-a") is True


def test_peer_env_is_none_without_any_routing_vars(monkeypatch):
    for name in ("COPILOT_EXTENSIONS_CONTEXT", "COPILOT_PLUGIN_ROOT", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert cp.peer_env() is None


def test_peer_env_strips_context_and_credentials_but_still_invokes(monkeypatch):
    """agent-worktrees ships with installationContext: required, so
    COPILOT_EXTENSIONS_CONTEXT is present on EVERY real invocation, not
    just some rare namespaced-cell edge case -- peer_env() must still
    return a usable (stripped) environment here, never refuse outright
    (an earlier revision did, which silently disabled this whole registry
    in every normal marketplace installation)."""
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "agent-worktrees@copilot-extensions")
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", "/some/agent-worktrees/payload/root")
    monkeypatch.setenv("GH_TOKEN", "secret-gh-token")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github-token")
    monkeypatch.setenv("SOME_OTHER_VAR", "kept")
    env = cp.peer_env()
    assert env is not None
    assert "COPILOT_EXTENSIONS_CONTEXT" not in env
    assert "COPILOT_PLUGIN_ROOT" not in env
    assert "GH_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env
    assert env.get("SOME_OTHER_VAR") == "kept"


def test_peer_env_strips_plugin_root_even_without_a_context(monkeypatch):
    """A consumer keying off COPILOT_PLUGIN_ROOT specifically (e.g.
    agent-codespaces' own marketplace-installation resolution) must never
    inherit agent-worktrees' own payload root either -- independent of
    whether COPILOT_EXTENSIONS_CONTEXT itself happens to be set."""
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", "/some/agent-worktrees/payload/root")
    env = cp.peer_env()
    assert env is not None
    assert "COPILOT_PLUGIN_ROOT" not in env


def test_peer_env_strips_whitespace_only_context(monkeypatch):
    """A whitespace-only COPILOT_EXTENSIONS_CONTEXT is still an explicit
    (if invalid) context to agent_codespaces.worktrees.explicit_context()
    (``bool(os.environ.get(...))`` -- no stripping there), NOT an absent
    one -- so peer_env() must still strip it (and the credential vars)
    rather than treating a whitespace value as "nothing set" and returning
    None (inherit unmodified), which would leave the caller's own
    cell-scoped GH_TOKEN/GITHUB_TOKEN reaching a sibling that then reads
    itself as being in (invalid) cell mode."""
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "   ")
    monkeypatch.setenv("GH_TOKEN", "secret-gh-token")
    monkeypatch.delenv("COPILOT_PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    env = cp.peer_env()
    assert env is not None
    assert "COPILOT_EXTENSIONS_CONTEXT" not in env
    assert "GH_TOKEN" not in env


def test_resolve_claim_status_uses_peer_launch_for_registered_peer_with_marketplace_suffix(
    tmp_path, monkeypatch,
):
    """A ``<plugin>@<marketplace>`` manifest must still select peer-launch."""
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "agent-worktrees@copilot-extensions")
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: True)
    captured = {}

    def fake_run(peer, *args, **kwargs):
        captured["peer"] = peer
        captured["args"] = args
        captured["timeout"] = kwargs["timeout"]
        return subprocess.CompletedProcess(
            ["same-cell"], 0, json.dumps({"exists": True, "state": "running"}), "",
        )

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=(r"C:\plugins\agent-codespaces\bin\agent-codespaces.cmd",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp.peer_launch_adapter, "run", fake_run)
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: pytest.fail("legacy fallback used"))
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    monkeypatch.setattr(cp.os, "name", "nt")
    monkeypatch.setenv("ComSpec", r"C:\Windows\System32\cmd.exe")
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result == {"available": True, "exists": True, "state": "running"}
    assert captured == {
        "peer": "agent-codespaces",
        "args": ("claim-status", "my-box-1"),
        "timeout": cp._CALLBACK_TIMEOUT_SECONDS,
    }


def test_resolve_claim_status_refusal_is_not_downgraded_to_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit")
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: True)

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(
        cp.peer_launch_adapter,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(cp.peer_launch_adapter.ContextRefused("refused")),
    )
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: pytest.fail("legacy fallback used"))
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result == {
        "available": False,
        "reason": "agent-codespaces@copilot-extensions claim-status callback failed",
        "callback_error": "refused",
    }


def test_resolve_claim_status_legacy_path_still_runs_without_explicit_context(tmp_path, monkeypatch):
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: False)
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": True, "state": "running"}), "",
        )

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp.subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result == {"available": True, "exists": True, "state": "running"}
    assert captured["cmd"] == ["agent-codespaces", "claim-status", "my-box-1"]
    assert captured["env"] is None


def test_resolve_claim_status_degrades_when_registered_peer_is_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit")
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: True)

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp.peer_launch_adapter, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(cp.subprocess, "run", lambda *a, **k: pytest.fail("legacy fallback used"))
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result == {
        "available": False,
        "reason": "agent-codespaces@copilot-extensions claim-status callback failed",
        "callback_error": "agent-codespaces is absent from this cell",
    }


def test_resolve_provider_argv_degrades_when_no_provider_registered(tmp_path):
    assert cp.resolve_provider_argv("codespace", plugins_root=tmp_path / "empty") is None


def test_resolve_provider_argv_degrades_when_kind_not_declared(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    assert cp.resolve_provider_argv("codespace", kind="reclaim", plugins_root=tmp_path) is None


def test_resolve_provider_argv_rejects_bad_kind():
    with pytest.raises(ValueError):
        cp.resolve_provider_argv("codespace", kind="delete")


def _stage_standalone_app(tmp_path, plugin_id: str, command_name: str, *, root_env: str):
    suite = tmp_path / ".copilot-extensions"
    worktrees_root = suite / "apps" / "agent-worktrees"
    worktrees_root.mkdir(parents=True)
    app_root = suite / "apps" / plugin_id
    version = "0.30.9-dev1"
    slot = app_root / "versions" / version
    venv = slot / ".venv"
    py_sub = venv / ("Scripts" if os.name == "nt" else "bin")
    py_sub.mkdir(parents=True)
    (app_root / "current-version").write_text(f"{version}\n", encoding="utf-8")
    (slot / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (venv / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    python = py_sub / ("python.exe" if os.name == "nt" else "python")
    python.write_text("", encoding="utf-8")
    if os.name != "nt":
        python.chmod(0o755)
    entry = slot / f"{command_name}.py"
    entry.write_text("print('{}')\n", encoding="utf-8")
    (slot / "application.json").write_text(
        json.dumps(
            {
                "name": plugin_id,
                "commands": [command_name],
                "root_environment": root_env,
            }
        ),
        encoding="utf-8",
    )
    payload_root = suite / "main-marketplace" / "plugins" / plugin_id
    payload_root.mkdir(parents=True)
    return suite, worktrees_root, app_root, python, entry, payload_root


def test_resolve_claim_status_uses_standalone_app_slot_directly(tmp_path, monkeypatch):
    suite, worktrees_root, app_root, python, entry, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("GH_TOKEN", "secret-token")
    monkeypatch.setenv("PYTHONPATH", "/ambient/bad")
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(cp.app_footprint, "current", lambda: cp.app_footprint.Layout(worktrees_root))

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": False, "detail": "no such task"}), "",
        )

    def fake_discover(_plugins_root):
        shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
            no_self_provision_env="AGENT_DISPATCH_NO_SELFPROVISION",
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(cp.subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    result = cp.resolve_claim_status("dispatch-task:task-42")
    assert result == {"available": True, "exists": False, "detail": "no such task"}
    assert captured["cmd"][0] == str(python)
    assert "-I" in captured["cmd"]
    assert str(entry) in captured["cmd"]
    assert captured["cmd"][-2:] == ["claim-status", "task-42"]
    assert captured["env"]["AGENT_DISPATCH_INSTALL_DIR"] == str(app_root)
    assert captured["env"]["AGENT_DISPATCH_NO_SELFPROVISION"] == "1"
    assert "GH_TOKEN" not in captured["env"]
    assert "PYTHONPATH" not in captured["env"]


def test_resolve_claim_status_app_slot_falls_back_on_root_override_or_invalid_manifest(
    tmp_path, monkeypatch,
):
    _suite, worktrees_root, _app_root, _python, _entry, payload_root = _stage_standalone_app(
        tmp_path,
        "agent-dispatch",
        "agent-dispatch",
        root_env="AGENT_DISPATCH_INSTALL_DIR",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_PLUGINS_DIR", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path / "custom-dispatch-root"))
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: False)
    monkeypatch.setattr(cp.app_footprint, "current", lambda: cp.app_footprint.Layout(worktrees_root))

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"exists": True, "state": "running"}), "",
        )

    shim = payload_root / "bin" / ("agent-dispatch.cmd" if os.name == "nt" else "agent-dispatch")

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="dispatch-task",
            plugin="agent-dispatch@copilot-extensions",
            plugin_root=str(payload_root),
            status_command=(str(shim),),
        )
        return {"dispatch-task": provider}, ()

    monkeypatch.setattr(cp.subprocess, "run", fake_run)
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)

    result = cp.resolve_claim_status("dispatch-task:task-99")
    assert result == {"available": True, "exists": True, "state": "running"}
    assert str(shim) in captured["cmd"]



def test_resolve_provider_argv_returns_resolved_command(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    assert cp.resolve_provider_argv("codespace", plugins_root=tmp_path) == ("agent-codespaces",)


def test_build_provider_argv_appends_safe_extra_tokens(tmp_path, monkeypatch):
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.build_provider_argv(
        "codespace", ("delete", True), ("cs-a", False), ("--force", True),
        kind="reclaim", plugins_root=tmp_path)
    assert result == ("agent-codespaces", "delete", "cs-a", "--force")


def test_build_provider_argv_refuses_unsafe_untrusted_token(tmp_path, monkeypatch):
    """The whole point of this helper: a caller can never forget to
    validate an untrusted appended token, unlike calling
    resolve_provider_argv() and appending by hand."""
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.build_provider_argv(
        "codespace", ("delete", True), ("cs-x&whoami", False), ("--force", True),
        kind="reclaim", plugins_root=tmp_path)
    assert result is None


def test_build_provider_argv_validates_untrusted_token_even_with_leading_dash(tmp_path, monkeypatch):
    """A leading-dash heuristic would be unsafe: a crafted untrusted value
    like ``--apply`` must still be validated (and here rejected) rather than
    mistaken for a trusted flag literal."""
    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            reclaim_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.build_provider_argv(
        "codespace", ("delete", True), ("--apply", False), ("--force", True),
        kind="reclaim", plugins_root=tmp_path)
    assert result is None


def test_build_provider_argv_degrades_when_no_provider_registered(tmp_path):
    result = cp.build_provider_argv(
        "codespace", ("delete", True), ("cs-a", False), plugins_root=tmp_path / "empty")
    assert result is None


def test_discovery_retains_provider_declared_provisioning_suppression(tmp_path, monkeypatch):
    root, plugins = _installed_plugins_tree(tmp_path, "fixture")
    _write_binstub(root, "fixture")
    _write_manifest(
        root, "raw-docker", status_command=["fixture", "raw-docker"],
        no_self_provision_env="FIXTURE_NO_SELFPROVISION",
    )
    monkeypatch.setattr(cp, "resolve_active_plugins", lambda: _active_report("fixture@copilot-extensions", root))
    providers, findings = cp.discover_claim_providers(plugins)
    assert not findings
    assert providers["raw-docker"].no_self_provision_env == "FIXTURE_NO_SELFPROVISION"
    assert providers["raw-docker"].status_command[1:] == ("raw-docker",)


def test_resolve_claim_status_reports_provider_refusal_detail(tmp_path, monkeypatch):
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(cp.peer_launch_adapter, "explicit_context", lambda: False)

    def fake_discover(_plugins_root):
        provider = cp.ClaimProviderManifest(
            namespace="codespace",
            plugin="agent-codespaces@copilot-extensions",
            plugin_root=str(tmp_path),
            status_command=("agent-codespaces",),
        )
        return {"codespace": provider}, ()

    monkeypatch.setattr(
        cp.subprocess, "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 2, "", "trace\nerror: claim is still bound to agent " + "x" * 600 + "\n",
        ),
    )
    monkeypatch.setattr(cp, "discover_claim_providers", fake_discover)
    result = cp.resolve_claim_status("codespace:my-box-1", plugins_root=tmp_path)
    assert result["available"] is False
    assert result["reason"] == "agent-codespaces@copilot-extensions claim-status callback failed"
    assert result["callback_error"].startswith("error: claim is still bound to agent x")
    assert len(result["callback_error"]) == 512
