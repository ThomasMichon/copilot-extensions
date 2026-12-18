"""Strictly typed tests for consolidated dynamic session guidance and 16 KiB budget."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str, module_name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, _SCRIPTS / name)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_dynamic_plugin(
    plugins_root: Path,
    name: str,
    *,
    counter_file: Path,
    has_own_hook: bool = False,
    crash: bool = False,
    version: str = "1.0.0",
) -> Path:
    plugin_dir = plugins_root / name
    (plugin_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": version}), encoding="utf-8"
    )
    hooks = (
        {"version": 1, "hooks": {"sessionStart": [{"type": "command", "bash": "write-session-guidance"}]}}
        if has_own_hook
        else {"version": 1, "hooks": {"sessionStart": []}}
    )
    (plugin_dir / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")
    if crash:
        writer_src = "import sys\nsys.exit(2)\n"
    else:
        writer_src = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "payload = json.loads(sys.stdin.read() or '{}')\n"
            "sid = payload['sessionId']\n"
            f"counter = Path({str(counter_file)!r})\n"
            "n = int(counter.read_text(encoding='utf-8')) + 1 if counter.exists() else 1\n"
            "counter.write_text(str(n), encoding='utf-8')\n"
            "copilot = Path.home() / '.copilot'\n"
            f"out = copilot / 'session-state' / sid / 'instructions' / {name!r} / 'session-guidance.instructions.md'\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            f"out.write_text(f'# {name} guidance run={{n}} cwd={{payload.get(\"cwd\", \"\")}}\\n', encoding='utf-8')\n"
            "print('{}')\n"
        )
    (plugin_dir / "scripts" / "write_session_guidance.py").write_text(
        writer_src, encoding="utf-8"
    )
    return plugin_dir


def test_dynamic_guidance_runs_caches_isolates_and_respects_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("session_dynamic_guidance.py", "_test_session_dynamic_guidance")
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    plugins_root = tmp_path / "copilot-extensions"
    plugins_root.mkdir()
    wt_home = tmp_path / "wt-home"
    wt_home.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(wt_home))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_DYNAMIC_GUIDANCE_CACHE_TTL_S", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_DYNAMIC_GUIDANCE_REFRESH", raising=False)

    (copilot / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "agent-codespaces@copilot-extensions": True,
                    "context-handoff@copilot-extensions": True,
                    "agent-dispatch@copilot-extensions": True,
                    "agent-ssh@copilot-extensions": True,
                    "budget-guidance@copilot-extensions": True,
                    "ai-attribution@copilot-extensions": True,
                    "agent-index@copilot-extensions": False,
                }
            }
        ),
        encoding="utf-8",
    )

    c_cs = tmp_path / "count-codespaces.txt"
    c_ch = tmp_path / "count-handoff.txt"
    c_dispatch = tmp_path / "count-dispatch.txt"
    c_budget = tmp_path / "count-budget.txt"
    c_ssh = tmp_path / "count-ssh.txt"
    c_idx = tmp_path / "count-index.txt"
    c_attr = tmp_path / "count-attr.txt"
    _make_dynamic_plugin(plugins_root, "agent-codespaces", counter_file=c_cs)
    _make_dynamic_plugin(plugins_root, "context-handoff", counter_file=c_ch)
    _make_dynamic_plugin(plugins_root, "agent-dispatch", counter_file=c_dispatch)
    _make_dynamic_plugin(plugins_root, "agent-ssh", counter_file=c_ssh)
    _make_dynamic_plugin(plugins_root, "budget-guidance", counter_file=c_budget)
    _make_dynamic_plugin(plugins_root, "agent-index", counter_file=c_idx)
    _make_dynamic_plugin(plugins_root, "ai-attribution", counter_file=c_attr, crash=True)

    # Older payloads can still contain venue and handoff writers. Exercise
    # the production defaults before enabling the remaining cacheable owner.
    first = mod.materialize_dynamic_session_guidance(
        {"sessionId": "sess-one", "cwd": str(tmp_path / "repo-a")},
        home=home,
        plugins_root=plugins_root,
    )
    assert first is not None
    assert first.cache_hits == ()
    assert first.executed == ("agent-dispatch",)
    assert "budget-guidance" not in mod.DYNAMIC_PLUGIN_NAMES
    assert "agent-index" in first.skipped
    assert first.failed == ("ai-attribution",)
    assert not c_cs.exists()
    assert not c_budget.exists()
    assert c_dispatch.read_text(encoding="utf-8") == "1"
    assert not c_ch.exists()
    assert not (copilot / "session-state" / "sess-one" / "instructions" / "context-handoff").exists()
    assert not c_ssh.exists()
    assert not c_idx.exists()

    settings = copilot / "settings.json"
    config = json.loads(settings.read_text(encoding="utf-8"))
    config["enabledPlugins"]["agent-index@copilot-extensions"] = True
    settings.write_text(json.dumps(config), encoding="utf-8")
    cold = mod.materialize_dynamic_session_guidance(
        {"sessionId": "sess-index", "cwd": str(tmp_path / "repo-a")},
        home=home, plugins_root=plugins_root,
    )
    assert cold is not None and set(cold.executed) == {"agent-index", "agent-dispatch"}
    assert c_idx.read_text(encoding="utf-8") == "1"
    second = mod.materialize_dynamic_session_guidance(
        {"sessionId": "sess-two", "cwd": str(tmp_path / "repo-a")},
        home=home,
        plugins_root=plugins_root,
    )
    assert second is not None
    assert second.cache_hits == ("agent-index",)
    assert second.executed == ("agent-dispatch",)
    assert c_idx.read_text(encoding="utf-8") == "1"
    assert c_dispatch.read_text(encoding="utf-8") == "3"
    cached_out = (
        copilot
        / "session-state"
        / "sess-two"
        / "instructions"
        / "agent-index"
        / "session-guidance.instructions.md"
    )
    assert cached_out.is_file()
    assert "agent-index guidance run=1" in cached_out.read_text(encoding="utf-8")

    # Force refresh bypasses cache read AND updates the cache so a subsequent
    # normal launch sees run=2 rather than reverting to stale run=1.
    monkeypatch.setenv("AGENT_WORKTREES_DYNAMIC_GUIDANCE_REFRESH", "1")
    third = mod.materialize_dynamic_session_guidance(
        {"sessionId": "sess-three", "cwd": str(tmp_path / "repo-a")},
        home=home,
        plugins_root=plugins_root,
    )
    assert third is not None
    assert third.cache_hits == ()
    assert "agent-index" in third.executed
    assert c_idx.read_text(encoding="utf-8") == "2"

    monkeypatch.delenv("AGENT_WORKTREES_DYNAMIC_GUIDANCE_REFRESH", raising=False)
    fourth = mod.materialize_dynamic_session_guidance(
        {"sessionId": "sess-four", "cwd": str(tmp_path / "repo-a")},
        home=home,
        plugins_root=plugins_root,
    )
    assert fourth is not None
    assert fourth.cache_hits == ("agent-index",)
    assert not c_ch.exists()
    assert not c_cs.exists()
    assert not c_ssh.exists()
    assert c_dispatch.read_text(encoding="utf-8") == "5"
    assert c_idx.read_text(encoding="utf-8") == "2"
    refreshed_out = (
        home
        / ".copilot"
        / "session-state"
        / "sess-four"
        / "instructions"
        / "agent-index"
        / "session-guidance.instructions.md"
    )
    assert "agent-index guidance run=2" in refreshed_out.read_text(encoding="utf-8")


def test_hook_client_16k_budget_preserves_6k_guidance_and_gracefully_trims_overflow() -> None:
    hook_client = _load_script("hook_client.py", "_test_hook_client_budget")
    assert hook_client._SESSION_GUIDANCE_MAX_BYTES == 16 * 1024

    catalog = (
        "## agent-worktrees session command catalog\n\n"
        "```json\n" + json.dumps({"agent-worktrees": {"argv": ["aw"]}}) + "\n```"
    )
    # 6 KiB payload (previously dropped by 4 KiB cap) fits completely now.
    medium_reg = catalog + "\n\n" + ("Checkout: repo=demo; " + "x" * 100 + "\n") * 50
    machine = "Machine: host-a"
    marker = "<!-- marker:v1 -->"
    medium_doc = hook_client._GUIDANCE_HEADER + medium_reg + "\n\n" + machine + "\n" + marker
    assert 4 * 1024 < len(medium_doc.encode("utf-8")) < 16 * 1024

    # >16 KiB payload trims gracefully while keeping command catalog, machine, and marker.
    dyn = _load_script("session_dynamic_guidance.py", "_test_dyn_budget")
    huge_reg = catalog + "\n\n" + ("Related: entry=" + "y" * 200 + "\n") * 120
    fitted = dyn.fit_guidance_budget(
        header=hook_client._GUIDANCE_HEADER,
        contexts=[huge_reg, "Optional decision context"],
        floor="",
        machine=machine,
        marker=marker,
        max_bytes=hook_client._SESSION_GUIDANCE_MAX_BYTES,
    )
    assert len(fitted.encode("utf-8")) <= hook_client._SESSION_GUIDANCE_MAX_BYTES
    assert "## agent-worktrees session command catalog" in fitted
    assert machine in fitted
    assert marker in fitted
    assert "was omitted because it exceeded the bounded file budget" not in fitted
    assert "truncated to fit 16 KiB budget" in fitted

    # Production loader & installer/publication/uninstall copy-list parity check.
    loaded = hook_client._load_sibling("session_dynamic_guidance.py")
    assert loaded is not None and callable(loaded.materialize_for_launch)
    plugin_root = _SCRIPTS.parent
    for rel in (
        "src/agent_worktrees/installer.py",
        "scripts/install.ps1",
        "scripts/install.sh",
        "scripts/runtime_install_publication.py",
        "scripts/uninstall-profile.json",
    ):
        text = (plugin_root / rel).read_text(encoding="utf-8")
        assert "session_catalog_consolidator.py" in text, rel
        assert "session_dynamic_guidance.py" in text, rel

    # Guard against live update failure ("Callback copy inventory differs from its declared scope"):
    # runtime_install_publication.HOOKS must exactly match install.ps1 and install.sh hook loops.
    import ast as _ast
    import re as _re

    pub_tree = _ast.parse(
        (plugin_root / "scripts" / "runtime_install_publication.py").read_text(encoding="utf-8")
    )
    declared_hooks: set[str] | None = None
    for node in pub_tree.body:
        if isinstance(node, _ast.Assign):
            for target in node.targets:
                if isinstance(target, _ast.Name) and target.id == "HOOKS":
                    val = _ast.literal_eval(node.value)
                    assert isinstance(val, tuple)
                    declared_hooks = {str(item) for item in val}
    assert declared_hooks is not None
    ps1_text = (plugin_root / "scripts" / "install.ps1").read_text(encoding="utf-8")
    ps1_match = _re.search(r"foreach \(\$script in @\(([^)]+)\)\)", ps1_text)
    assert ps1_match is not None
    ps1_hooks = set(_re.findall(r"'([^']+)'", ps1_match.group(1)))
    assert ps1_hooks == declared_hooks, f"install.ps1 vs runtime_install_publication.HOOKS diff: {ps1_hooks ^ declared_hooks}"

    sh_text = (plugin_root / "scripts" / "install.sh").read_text(encoding="utf-8")
    sh_match = _re.search(r"for script in ([^;]+); do", sh_text)
    assert sh_match is not None
    sh_hooks = set(sh_match.group(1).split())
    assert sh_hooks == declared_hooks, f"install.sh vs runtime_install_publication.HOOKS diff: {sh_hooks ^ declared_hooks}"

    uninstall_bins = set(json.loads((plugin_root / "scripts" / "uninstall-profile.json").read_text(encoding="utf-8"))["bin_entries"])
    assert declared_hooks <= uninstall_bins, f"uninstall-profile.json missing: {declared_hooks - uninstall_bins}"


def test_over_4k_owner_read_silent_exit_preemption_inventory_and_context_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dyn = _load_script("session_dynamic_guidance.py", "_test_dyn_hardening")
    runtime = _load_script("hook_runtime.py", "_test_hook_runtime_16k")

    # 1. ai-attribution stays live (cacheable=False) to preserve its own invalidation rules.
    spec_by_name = {s.name: s for s in dyn.DYNAMIC_PLUGIN_SPECS}
    assert spec_by_name["ai-attribution"].cacheable is False

    # 2. >4 KiB (6 KiB) guidance file still exposes its launch owner to hook_runtime.write_guidance.
    home = tmp_path / "home"
    home.mkdir()
    payload: dict[str, object] = {
        "sessionId": "session-6k",
        "timestamp": 1700000000,
        "source": "new",
        "cwd": str(home),
        "_agentWorktrees": {"pluginVersion": "1.0.0"},
    }
    target = runtime.guidance_target(home, "session-6k")
    assert target is not None
    marker = runtime.guidance_marker(payload)
    assert marker.strip() != ""
    body_6k = "# Agent Worktrees session guidance\n\n" + ("x" * 6000) + "\n" + marker
    assert runtime.write_guidance(target, lambda: body_6k, payload, claim_launch=True) is True
    # Same-launch rewrite (claim_launch=False) must still recognize the owner in the 6 KiB file.
    assert runtime.write_guidance(target, lambda: body_6k + "\n", payload, claim_launch=False) is True

    # 3. Silent exit-0 without producing staged output removes stale real guidance and records failure.
    copilot = home / ".copilot"
    copilot.mkdir(exist_ok=True)
    plugins_root = tmp_path / "copilot-extensions"
    plugins_root.mkdir()
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-home"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # Exercise legacy writers explicitly, independent of the default roster.
    legacy = (
        dyn.DynamicPluginSpec("agent-ssh", cacheable=True, cache_ttl_s=120.0, timeout_s=10.0),
        dyn.DynamicPluginSpec("agent-codespaces", cacheable=True, cache_ttl_s=120.0, timeout_s=8.0),
    )
    silent_dir = plugins_root / "agent-ssh"
    (silent_dir / "scripts").mkdir(parents=True)
    (silent_dir / "plugin.json").write_text(json.dumps({"name": "agent-ssh", "version": "1.0.0"}), encoding="utf-8")
    (silent_dir / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8")
    (silent_dir / "scripts" / "write_session_guidance.py").write_text("print('{}')\n", encoding="utf-8")

    # Legacy installed_plugins inventory without enabledPlugins: true must NOT activate agent-ssh.
    (copilot / "settings.json").write_text(
        json.dumps({"installed_plugins": [{"name": "agent-ssh", "marketplace": "copilot-extensions", "enabled": True}]}),
        encoding="utf-8",
    )
    inv_res = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-inv", "cwd": str(tmp_path)}, home=home, plugins_root=plugins_root, specs=legacy
    )
    assert inv_res is not None and "agent-ssh" in inv_res.skipped

    # Now enable via source-qualified enabledPlugins -> silent exit-0 clears stale guidance.
    (copilot / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"agent-ssh@copilot-extensions": True}}),
        encoding="utf-8",
    )
    stale = copilot / "session-state" / "session-silent" / "instructions" / "agent-ssh" / "session-guidance.instructions.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("# stale\n", encoding="utf-8")
    silent_res = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-silent", "cwd": str(tmp_path)}, home=home, plugins_root=plugins_root, specs=legacy
    )
    assert silent_res is not None
    assert "agent-ssh" in silent_res.failed
    assert not stale.exists()

    # 4. Preempted overlapping launch: writer actually executes (creates c_cs), then ownership
    #    is lost before publication so completed staged output is rejected under lock.
    c_cs = tmp_path / "c-preempt.txt"
    _make_dynamic_plugin(plugins_root, "agent-codespaces", counter_file=c_cs)
    (copilot / "settings.json").write_text(
        "// Managed settings header\n"
        + json.dumps({"enabledPlugins": {"agent-codespaces@copilot-extensions": True}}),
        encoding="utf-8",
    )
    newer_file = copilot / "session-state" / "session-preempt" / "instructions" / "agent-codespaces" / "session-guidance.instructions.md"
    newer_file.parent.mkdir(parents=True)
    newer_file.write_text("# newer launch wins\n", encoding="utf-8")

    preempted = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-preempt", "cwd": str(tmp_path)},
        specs=legacy,
        home=home,
        plugins_root=plugins_root,
        is_current_owner=lambda: not c_cs.exists(),
    )
    assert c_cs.exists()
    assert preempted is None
    assert newer_file.read_text(encoding="utf-8") == "# newer launch wins\n"

    # 4b. A retired writer must not receive a launch deadline or be cached.
    assert "agent-ssh" not in spec_by_name
    assert "agent-codespaces" not in spec_by_name
    assert dyn._is_cacheable_guidance("# Agent SSH\n\nGuidance unavailable for this session.\n") is False
    assert dyn._is_cacheable_guidance("# Agent SSH\n\n## agent-ssh session command catalog\n") is True

    # 5. Explicit COPILOT_EXTENSIONS_CONTEXT skips sibling dynamic writers instead of forwarding foreign receipts.
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "foreign-receipt.json"))
    ctx_res = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-ctx", "cwd": str(tmp_path)},
        home=home,
        plugins_root=plugins_root,
    )
    assert ctx_res is not None
    assert ctx_res.executed == ()
    assert set(ctx_res.skipped) == set(spec_by_name)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    # 6. Leading // comment header in config.json is stripped, malformed sibling hooks.json shape
    #    (`[]`) does not crash other writers, and COPILOT_EXTENSIONS_GUIDANCE_DEADLINE uses perf_counter().
    import time as _time

    trusted_repo = tmp_path / "trusted-repo"
    (trusted_repo / ".github" / "copilot").mkdir(parents=True)
    (copilot / "config.json").write_text(
        "// Managed by Copilot CLI\n// Do not edit header\n"
        + json.dumps({"trustedFolders": [str(trusted_repo.resolve())]}),
        encoding="utf-8",
    )
    (copilot / "settings.json").write_text(json.dumps({"enabledPlugins": {}}), encoding="utf-8")
    (trusted_repo / ".github" / "copilot" / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "agent-dispatch@copilot-extensions": True,
                    "ai-attribution@copilot-extensions": True,
                }
            }
        ),
        encoding="utf-8",
    )
    # Malformed hooks.json shape (`[]`) on agent-dispatch must be isolated, not raise AttributeError.
    malformed_dir = plugins_root / "agent-dispatch"
    (malformed_dir / "scripts").mkdir(parents=True)
    (malformed_dir / "hooks.json").write_text("[]", encoding="utf-8")
    (malformed_dir / "scripts" / "write_session_guidance.py").write_text("print('{}')\n", encoding="utf-8")

    # ai-attribution records the handed-off COPILOT_EXTENSIONS_GUIDANCE_DEADLINE for perf_counter verification.
    deadline_probe = tmp_path / "observed-deadline.txt"
    attr_dir = plugins_root / "ai-attribution"
    (attr_dir / "scripts").mkdir(parents=True)
    (attr_dir / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8")
    (attr_dir / "scripts" / "write_session_guidance.py").write_text(
        "import json, os, sys\nfrom pathlib import Path\n"
        "p = json.loads(sys.stdin.read() or '{}')\n"
        f"Path({str(deadline_probe)!r}).write_text(os.environ.get('COPILOT_EXTENSIONS_GUIDANCE_DEADLINE', ''), encoding='utf-8')\n"
        "out = Path.home() / '.copilot' / 'session-state' / p['sessionId'] / 'instructions' / 'ai-attribution' / 'session-guidance.instructions.md'\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('# attribution ok\\n', encoding='utf-8')\n"
        "print('{}')\n",
        encoding="utf-8",
    )
    t_before = _time.perf_counter()
    res_hc = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-hc", "cwd": str(trusted_repo)},
        home=home,
        plugins_root=plugins_root,
        overall_deadline_s=8.0,
    )
    t_after = _time.perf_counter()
    assert res_hc is not None
    assert "ai-attribution" in res_hc.executed
    observed = float(deadline_probe.read_text(encoding="utf-8"))
    # Must be a perf_counter deadline bounded by writer's timeout (8s), NOT Unix epoch (~1.7e9).
    assert t_before < observed <= t_after + 8.5


def test_stalled_separate_session_contributor_cleaned_before_outer_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writer cleanup reserve stays strictly inside outer cutoff so separate-session children exit."""
    import os
    import time as _time

    dyn = _load_script("session_dynamic_guidance.py", "_test_dyn_stalled_ssh")
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    plugins_root = tmp_path / "copilot-extensions"
    ssh_dir = plugins_root / "agent-ssh"
    (ssh_dir / "scripts").mkdir(parents=True)
    (ssh_dir / "plugin.json").write_text(json.dumps({"name": "agent-ssh", "version": "1.0.0"}), encoding="utf-8")
    (ssh_dir / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8")
    (copilot / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"agent-ssh@copilot-extensions": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-home"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    child_pid_file = tmp_path / "stalled-child.pid"
    deadline_file = tmp_path / "ssh-deadline.txt"
    (ssh_dir / "scripts" / "write_session_guidance.py").write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "p = json.loads(sys.stdin.read() or '{}')\n"
        "raw_dl = os.environ.get('COPILOT_EXTENSIONS_GUIDANCE_DEADLINE', '')\n"
        f"Path({str(deadline_file)!r}).write_text(raw_dl, encoding='utf-8')\n"
        "dl = float(raw_dl)\n"
        "kw = {'start_new_session': True} if os.name != 'nt' else {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)\n"
        f"Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "work_timeout = max(0.1, dl - time.perf_counter() - 1.5)\n"
        "try:\n"
        "    child.communicate(timeout=work_timeout)\n"
        "except subprocess.TimeoutExpired:\n"
        "    if os.name != 'nt':\n"
        "        try:\n"
        "            os.killpg(child.pid, signal.SIGKILL)\n"
        "        except ProcessLookupError:\n"
        "            pass\n"
        "    else:\n"
        "        child.kill()\n"
        "    child.wait(timeout=2.0)\n"
        "out = Path.home() / '.copilot' / 'session-state' / p['sessionId'] / 'instructions' / 'agent-ssh' / 'session-guidance.instructions.md'\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('# Agent SSH session guidance\\n\\n## SSH snapshot unavailable\\n', encoding='utf-8')\n"
        "print('{}')\n",
        encoding="utf-8",
    )

    spec = dyn.DynamicPluginSpec("agent-ssh", cacheable=True, cache_ttl_s=120.0, timeout_s=2.5)
    t_before = _time.perf_counter()
    res = dyn.materialize_dynamic_session_guidance(
        {"sessionId": "session-stalled-ssh", "cwd": str(tmp_path)},
        home=home,
        plugins_root=plugins_root,
        specs=(spec,),
        overall_deadline_s=2.5,
    )
    t_after = _time.perf_counter()
    assert res is not None
    assert "agent-ssh" in res.executed
    observed_dl = float(deadline_file.read_text(encoding="utf-8"))
    # Outer deadline must NOT be inflated above the true outer cutoff (t_before + 2.5s).
    assert t_before < observed_dl <= t_before + 3.0
    assert (t_after - t_before) < 2.5

    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
    # Separate-session stalled child must already be dead (reaped by writer before outer cutoff).
    if sys.platform == "win32":
        import ctypes

        windll = getattr(ctypes, "windll")
        handle = windll.kernel32.OpenProcess(0x100000, False, child_pid)
        if handle:
            try:
                wait_rc = windll.kernel32.WaitForSingleObject(handle, 0)
                assert wait_rc == 0, f"stalled child {child_pid} still alive"
            finally:
                windll.kernel32.CloseHandle(handle)
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)


def test_terminate_process_tree_safety_and_outer_timeout_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct safety tests for _terminate_process_tree across both platforms plus outer timeout."""
    dyn = _load_script("session_dynamic_guidance.py", "_test_dyn_term_safety")

    class _FakeProc:
        def __init__(self, pid: int, exit_code: int | None = None) -> None:
            self.pid = pid
            self._exit_code = exit_code
            self.killed = 0
            self.waits: list[float] = []

        def poll(self) -> int | None:
            return self._exit_code

        def kill(self) -> None:
            self.killed += 1
            self._exit_code = -9

        def wait(self, timeout: float | None = None) -> int:
            self.waits.append(0.0 if timeout is None else timeout)
            return 0 if self._exit_code is None else self._exit_code

    # 1. Exited root refuses destructive PID-based teardown on both platforms.
    killpg_calls: list[tuple[int, int]] = []
    run_calls: list[list[str]] = []
    monkeypatch.setattr(dyn.os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)), raising=False)
    monkeypatch.setattr(dyn.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(dyn.subprocess, "run", lambda argv, **kw: run_calls.append(list(argv)))

    exited = _FakeProc(pid=4242, exit_code=0)
    dyn._terminate_process_tree(exited)
    assert killpg_calls == []
    assert run_calls == []
    assert exited.killed == 0
    assert exited.waits == []

    # 2. Invalid/non-positive PID refuses destructive calls.
    bad_pid = _FakeProc(pid=0, exit_code=None)
    dyn._terminate_process_tree(bad_pid)
    assert killpg_calls == []
    assert run_calls == []
    assert bad_pid.killed == 0

    # 3. POSIX branch: owned group (pgid == pid) uses killpg and settles wait();
    #    mismatched group (pgid != pid) refuses killpg and kills only proc.
    monkeypatch.setattr(dyn.os, "name", "posix")
    monkeypatch.setattr(dyn.signal, "SIGKILL", 9, raising=False)
    owned_posix = _FakeProc(pid=5150, exit_code=None)
    monkeypatch.setattr(dyn.os, "getpgid", lambda pid: 5150, raising=False)
    dyn._terminate_process_tree(owned_posix)
    assert killpg_calls == [(5150, 9)]
    assert owned_posix.killed == 0
    assert owned_posix.waits == [1.0]

    killpg_calls.clear()
    foreign_pgid = _FakeProc(pid=5151, exit_code=None)
    monkeypatch.setattr(dyn.os, "getpgid", lambda pid: 1, raising=False)
    dyn._terminate_process_tree(foreign_pgid)
    assert killpg_calls == [], "must never killpg a mismatched/foreign process group"
    assert foreign_pgid.killed == 1
    assert foreign_pgid.waits == [1.0]

    # 4. Windows branch: live owned pid invokes taskkill /T /F /PID <pid> + wait();
    #    missing taskkill falls back to proc.kill() + wait().
    monkeypatch.setattr(dyn.os, "name", "nt")
    monkeypatch.setattr(dyn.shutil, "which", lambda name: "C:\\Windows\\System32\\taskkill.exe")
    owned_win = _FakeProc(pid=6160, exit_code=None)
    dyn._terminate_process_tree(owned_win)
    assert run_calls == [["C:\\Windows\\System32\\taskkill.exe", "/T", "/F", "/PID", "6160"]]
    assert owned_win.waits == [1.0]

    run_calls.clear()
    monkeypatch.setattr(dyn.shutil, "which", lambda name: None)
    fallback_win = _FakeProc(pid=6161, exit_code=None)
    dyn._terminate_process_tree(fallback_win)
    assert run_calls == []
    assert fallback_win.killed == 1
    assert fallback_win.waits == [1.0]

    # 5. Restore real OS hooks and exercise the outer timeout path end-to-end.
    monkeypatch.undo()
    dyn_real = _load_script("session_dynamic_guidance.py", "_test_dyn_outer_timeout")
    terminated_pids: list[int] = []
    orig_term = dyn_real._terminate_process_tree

    def _spy_term(proc: object) -> None:
        terminated_pids.append(int(getattr(proc, "pid", 0)))
        orig_term(proc)

    monkeypatch.setattr(dyn_real, "_terminate_process_tree", _spy_term)
    home = tmp_path / "timeout-home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    plugins_root = tmp_path / "timeout-plugins"
    hang_dir = plugins_root / "agent-codespaces"
    (hang_dir / "scripts").mkdir(parents=True)
    (hang_dir / "plugin.json").write_text(json.dumps({"name": "agent-codespaces", "version": "1.0.0"}), encoding="utf-8")
    (hang_dir / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8")
    (hang_dir / "scripts" / "write_session_guidance.py").write_text(
        "import time\ntime.sleep(30)\n", encoding="utf-8"
    )
    (copilot / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"agent-codespaces@copilot-extensions": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "wt-home-to"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)

    res = dyn_real.materialize_dynamic_session_guidance(
        {"sessionId": "session-outer-to", "cwd": str(tmp_path)},
        home=home,
        plugins_root=plugins_root,
        specs=(dyn_real.DynamicPluginSpec("agent-codespaces", cacheable=True, cache_ttl_s=120.0, timeout_s=0.6),),
        overall_deadline_s=0.8,
    )
    assert res is not None
    assert "agent-codespaces" in res.failed
    assert len(terminated_pids) == 1 and terminated_pids[0] > 0





