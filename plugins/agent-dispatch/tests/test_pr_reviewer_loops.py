"""Focused tests for the global:pr-reviewer registrar core (pr_reviewer_loops)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.pr_reviewer_loops import (
    BASE_PR_SERVICE_CAPABILITIES,
    PR_SERVICE_CAPABILITIES_SCHEMA,
    STEER_RETAINED_CAPABILITY,
    clear_pr_service_runtime_probe_cache,
    probe_pr_service_runtime,
    verify_pr_service_emitter_spec,
)
from agent_dispatch.producers import emitter as emitter_mod
from agent_dispatch.producers import emitter_relevance
from agent_dispatch.producers import evaluator as evaluator_mod
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar import RegistrarError
from agent_dispatch.registrar_recipes import resolve_extends
from agent_dispatch.registrar_reconcile import declaration_to_registration
from agent_dispatch.reviewer_loops import expand_reviewer_loop


def _sample_declaration(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "name": "repo-charter-review",
        "extends": "global:pr-reviewer",
        "repo": "forge.example/owner/project",
        "task_label": "repo-charter-review",
        "pr_service": {
            "target": "project",
            "reviewer": "bot-reviewer",
            "provider": "gitea",
            "endpoint": "https://forge.example",
            "expected_repo": "owner/project",
            "account": "bot-reviewer",
            "max_age_seconds": 1800,
            "interval_seconds": 30,
            "steer_retained": True,
        },
        "pool": {
            "name": "repo-charter-reviewers",
            "concurrency": 2,
            "body": {
                "agent": "custom-dispatch-reviewer",
                "charter": "custom-plugin:custom-dispatch-reviewer",
            },
        },
        "filters": {"permit": {"machine": ["worker-host"]}},
        "owner": "owner",
        "description": "Charter-backed PR reviewer subscribed to agent-pull-requests.",
    }
    doc.update(overrides)
    return doc


def test_global_pr_reviewer_expands_into_valid_emitter_evaluator_and_charter_pool(
    tmp_path: Path,
) -> None:
    resolved = resolve_extends(_sample_declaration(), base_dir=tmp_path)
    expanded = expand_reviewer_loop(resolved)
    assert len(expanded) == 3

    by_kind = {decl.kind: decl for decl in expanded}
    assert set(by_kind) == {"emitter", "evaluator", "supervised-lane"}

    # 1. Emitter spec validates cleanly under producers.emitter and emitter_relevance.
    em_spec: dict[str, Any] = dict(by_kind["emitter"].spec)
    emitter_mod.validate_spec(em_spec)
    emitter_relevance.validate_config(em_spec)
    em_cmd: list[str] = em_spec["command"]
    assert em_cmd[:3] == ["agent-pull-requests", "master", "emit-reviewer"]
    assert "--target" in em_cmd and "project" in em_cmd
    assert "--reviewer" in em_cmd and "bot-reviewer" in em_cmd
    assert "--provider" in em_cmd and "gitea" in em_cmd
    assert "--dispatch-repo" in em_cmd and "forge.example/owner/project" in em_cmd
    assert "--steer-retained" in em_cmd
    assert "--check-retained" in em_spec["relevance"]["command"]
    assert "{change_ref}" in em_spec["side_load"]["command"]
    assert em_spec["require_verification"] is True

    # 2. Evaluator spec loads as a real trusted ScriptEvaluator.
    ev_spec: dict[str, Any] = dict(by_kind["evaluator"].spec)
    ev_ref: str = str(ev_spec["evaluator_ref"])
    assert ev_ref == em_spec["evaluator_ref"]
    loaded_eval = evaluator_mod.load_evaluator(ev_spec["evaluator_spec"], evaluator_ref=ev_ref)
    assert isinstance(loaded_eval, evaluator_mod.ScriptEvaluator)
    assert list(loaded_eval.argv[:3]) == ["agent-pull-requests", "master", "evaluate-reviewer"]

    # 3. Pool preserves repo's custom charter overlay and headless reviewer labels.
    pool = by_kind["supervised-lane"]
    assert pool.name == "repo-charter-reviewers"
    assert pool.concurrency == 2
    assert pool.body.type == "headless"
    assert pool.body.agent == "custom-dispatch-reviewer"
    assert pool.body.charter == "custom-plugin:custom-dispatch-reviewer"
    assert "repo-charter-review" in pool.body.disposable_cli_labels
    assert "repo-charter-review" in pool.body.idle_nudge_exempt_labels
    assert "repo-charter-review" in pool.body.steering_disallowed_labels


def test_pr_service_explicit_dispatch_command_and_no_steer(tmp_path: Path) -> None:
    doc = _sample_declaration()
    doc["pr_service"]["steer_retained"] = False
    doc["pr_service"]["dispatch_command"] = "/usr/local/bin/agent-dispatch"
    resolved = resolve_extends(doc, base_dir=tmp_path)
    em_spec: dict[str, Any] = dict({d.kind: d for d in expand_reviewer_loop(resolved)}["emitter"].spec)
    em_cmd: list[str] = em_spec["command"]
    sl_cmd: list[str] = em_spec["side_load"]["command"]
    assert "--steer-retained" not in em_cmd
    assert "--dispatch-command" not in em_cmd
    assert "--steer-retained" not in sl_cmd
    assert "--dispatch-command" not in sl_cmd

    doc2 = _sample_declaration()
    doc2["pr_service"]["dispatch_command"] = "/usr/local/bin/agent-dispatch"
    resolved2 = resolve_extends(doc2, base_dir=tmp_path)
    em_spec2: dict[str, Any] = dict({d.kind: d for d in expand_reviewer_loop(resolved2)}["emitter"].spec)
    em_cmd2: list[str] = em_spec2["command"]
    assert "--dispatch-command" in em_cmd2
    assert "/usr/local/bin/agent-dispatch" in em_cmd2
    assert "--steer-retained" not in em_cmd2


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda d: d["pr_service"].update({"bogus": 1}), "unknown key"),
        (lambda d: d["pr_service"].update({"provider": "svn"}), "expected 'github' or 'gitea'"),
        (lambda d: d["pr_service"].update({"endpoint": "http://insecure.example"}), "https://"),
        (lambda d: d["pr_service"].pop("target"), "pr_service.target"),
        (lambda d: d.update({"emitter": {"command": ["/bin/true"]}}), "cannot combine pr_service"),
    ],
)
def test_pr_service_validation_rejects_malformed_declarations(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], Any], match: str,
) -> None:
    doc = _sample_declaration()
    mutate(doc)
    resolved = resolve_extends(doc, base_dir=tmp_path)
    with pytest.raises(RegistrarError, match=match):
        expand_reviewer_loop(resolved)


def test_pr_service_runtime_probe_mixed_version_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Old or rolled-back agent-pull-requests rejects `master capabilities --json` -> actionable error.
    def old_runtime(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 2, "", "invalid choice: 'capabilities'")

    with pytest.raises(RegistrarError, match="upgrade agent-pull-requests"):
        probe_pr_service_runtime("agent-pull-requests", require_steer_retained=True, runner=old_runtime)

    # Partial runtime missing steer-retained capability -> rejected when required, accepted when optional.
    partial_doc = json.dumps(
        {
            "schema": PR_SERVICE_CAPABILITIES_SCHEMA,
            "version": 1,
            "capabilities": sorted(BASE_PR_SERVICE_CAPABILITIES),
        }
    )

    def partial_runtime(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, partial_doc, "")

    with pytest.raises(RegistrarError, match=STEER_RETAINED_CAPABILITY):
        probe_pr_service_runtime("agent-pull-requests", require_steer_retained=True, runner=partial_runtime)
    assert BASE_PR_SERVICE_CAPABILITIES <= probe_pr_service_runtime(
        "agent-pull-requests", require_steer_retained=False, runner=partial_runtime,
    )

    # declaration_to_registration stays pure/side-effect-free (no subprocesses under SQLite locks).
    resolved = resolve_extends(_sample_declaration(), base_dir=tmp_path)
    emitter_decl = next(d for d in expand_reviewer_loop(resolved) if d.kind == "emitter")

    def _forbid_run(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("declaration_to_registration must not spawn subprocesses")

    monkeypatch.setattr("agent_dispatch.pr_reviewer_loops.subprocess.run", _forbid_run)
    reg = declaration_to_registration(emitter_decl, machine="worker-host")
    assert reg["kind"] == "emitter"

    # Unlocked execution probe honors cwd + env PATH and invalidates cache when the binary changes.
    clear_pr_service_runtime_probe_cache()
    work_dir = tmp_path / "repo"
    bin_dir = work_dir / "bin"
    bin_dir.mkdir(parents=True)
    fake_bin = bin_dir / "agent-pull-requests"
    fake_bin.write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    rel_doc = _sample_declaration()
    rel_doc["pr_service"]["apr_command"] = "./bin/agent-pull-requests"
    rel_doc["emitter"] = {"cwd": str(work_dir), "env": {"PATH": str(bin_dir)}}
    rel_em_spec: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(rel_doc, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    probe_calls: list[tuple[list[str], Any, Any]] = []
    full_doc = json.dumps(
        {
            "schema": PR_SERVICE_CAPABILITIES_SCHEMA,
            "version": 1,
            "capabilities": sorted(BASE_PR_SERVICE_CAPABILITIES | {STEER_RETAINED_CAPABILITY}),
        }
    )

    def _recording_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        probe_calls.append((argv, kw.get("cwd"), (kw.get("env") or {}).get("PATH")))
        return subprocess.CompletedProcess(argv, 0, full_doc, "")

    monkeypatch.setattr("agent_dispatch.pr_reviewer_loops.subprocess.run", _recording_run)
    assert verify_pr_service_emitter_spec(rel_em_spec) is not None
    assert verify_pr_service_emitter_spec(rel_em_spec) is not None
    assert len(probe_calls) == 1  # cached for unchanged binary
    assert probe_calls[0][0][0] == str(fake_bin.resolve())
    assert probe_calls[0][1] == str(work_dir)
    assert probe_calls[0][2] == str(bin_dir)

    # Replacing the binary (different size) invalidates the cache immediately.
    fake_bin.write_text("#!/bin/sh\necho v2-upgraded-runtime\n", encoding="utf-8")
    assert verify_pr_service_emitter_spec(rel_em_spec) is not None
    assert len(probe_calls) == 2
    clear_pr_service_runtime_probe_cache()


def test_pr_service_propagates_cwd_and_env_to_script_evaluator(tmp_path: Path) -> None:
    work_dir = tmp_path / "repo"
    bin_dir = work_dir / "bin"
    bin_dir.mkdir(parents=True)
    fake_bin = bin_dir / "agent-pull-requests"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    doc = _sample_declaration()
    doc["pr_service"]["apr_command"] = "./bin/agent-pull-requests"
    doc["emitter"] = {
        "cwd": str(work_dir),
        "env": {"PATH": str(bin_dir), "AGENT_PULL_REQUESTS_MASTER_CONFIG": "/tmp/custom-master.json"},
    }
    decls = {d.kind: d for d in expand_reviewer_loop(resolve_extends(doc, base_dir=tmp_path))}
    ev_spec: dict[str, Any] = dict(decls["evaluator"].spec)
    assert ev_spec["evaluator_spec"]["cwd"] == str(work_dir)
    assert ev_spec["evaluator_spec"]["env"]["AGENT_PULL_REQUESTS_MASTER_CONFIG"] == "/tmp/custom-master.json"

    seen: list[tuple[list[str], Any, dict[str, str]]] = []

    def _eval_runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append((list(argv), kw.get("cwd"), dict(kw.get("env") or {})))
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"decision": "confirm", "reason": "merged"}), "",
        )

    loaded = evaluator_mod.load_evaluator(
        ev_spec["evaluator_spec"],
        evaluator_ref=str(ev_spec["evaluator_ref"]),
        runner=_eval_runner,
    )
    decisions = loaded.evaluate({"type": "task.submitted", "task": {"id": "t-1"}})
    assert len(decisions) == 1 and isinstance(decisions[0], evaluator_mod.Confirm)
    assert len(seen) == 1
    assert seen[0][0][0] == str(fake_bin.resolve())
    assert seen[0][1] == str(work_dir)
    assert seen[0][2]["PATH"] == str(bin_dir)
    assert seen[0][2]["AGENT_PULL_REQUESTS_MASTER_CONFIG"] == "/tmp/custom-master.json"


def test_pr_service_persisted_probe_reused_across_ticks_and_invalidates_on_current_version(
    tmp_path: Path,
) -> None:
    clear_pr_service_runtime_probe_cache()
    rt_root = tmp_path / "apr-runtime"
    (rt_root / "versions" / "0.13.0-dev1").mkdir(parents=True)
    (rt_root / "versions" / "0.12.0-dev1").mkdir(parents=True)
    cur_ver = rt_root / "current-version"
    cur_ver.write_text("0.13.0-dev1\n", encoding="utf-8")

    launcher = tmp_path / "agent-pull-requests"
    launcher.write_text(f"#!/usr/bin/env bash\n_root={rt_root}\nexec true\n", encoding="utf-8")
    launcher.chmod(0o755)
    cache_file = tmp_path / "emitter.pr-service-caps.json"

    doc = _sample_declaration()
    doc["pr_service"]["apr_command"] = str(launcher)
    em_spec: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(doc, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    full_doc = json.dumps(
        {
            "schema": PR_SERVICE_CAPABILITIES_SCHEMA,
            "version": 1,
            "capabilities": sorted(BASE_PR_SERVICE_CAPABILITIES | {STEER_RETAINED_CAPABILITY}),
        }
    )
    probe_count = 0

    def _new_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal probe_count
        probe_count += 1
        return subprocess.CompletedProcess(argv, 0, full_doc, "")

    # Tick 1 (cold): runs 1 probe and persists evidence to cache_file.
    assert verify_pr_service_emitter_spec(em_spec, runner=_new_runner, cache_path=cache_file) is not None
    assert probe_count == 1 and cache_file.is_file()

    # Tick 2 (fresh subprocess simulated by clearing in-memory cache): 0 extra probes!
    clear_pr_service_runtime_probe_cache()
    assert verify_pr_service_emitter_spec(em_spec, runner=_new_runner, cache_path=cache_file) is not None
    assert probe_count == 1

    # Roll back selected slot via current-version without touching the launcher file -> cache invalidates!
    cur_ver.write_text("0.12.0-dev1\n", encoding="utf-8")
    clear_pr_service_runtime_probe_cache()

    def _rolled_back_runner(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal probe_count
        probe_count += 1
        return subprocess.CompletedProcess(argv, 2, "", "invalid choice: 'capabilities'")

    with pytest.raises(RegistrarError, match="upgrade agent-pull-requests"):
        verify_pr_service_emitter_spec(em_spec, runner=_rolled_back_runner, cache_path=cache_file)
    assert probe_count == 2
    clear_pr_service_runtime_probe_cache()


def test_pr_service_shell_escaped_and_namespaced_launchers_invalidate_and_skip_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_pr_service_runtime_probe_cache()
    full_doc = json.dumps(
        {
            "schema": PR_SERVICE_CAPABILITIES_SCHEMA,
            "version": 1,
            "capabilities": sorted(BASE_PR_SERVICE_CAPABILITIES | {STEER_RETAINED_CAPABILITY}),
        }
    )

    # 1. Shell-escaped legacy _root= path with spaces (backslash-escaped).
    spaced_root = tmp_path / "apr runtime dir"
    (spaced_root / "versions" / "0.13.0-dev1").mkdir(parents=True)
    (spaced_root / "versions" / "0.12.0-dev1").mkdir(parents=True)
    (spaced_root / "current-version").write_text("0.13.0-dev1\n", encoding="utf-8")
    escaped_root = str(spaced_root).replace(" ", r"\ ")
    spaced_launcher = tmp_path / "apr-escaped"
    spaced_launcher.write_text(f"#!/usr/bin/env bash\n_root={escaped_root}\nexec true\n", encoding="utf-8")
    spaced_launcher.chmod(0o755)
    spaced_cache = tmp_path / "spaced.caps.json"
    calls = 0

    def _ok(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(argv, 0, full_doc, "")

    def _fail(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(argv, 2, "", "unsupported")

    doc_sp = _sample_declaration()
    doc_sp["pr_service"]["apr_command"] = str(spaced_launcher)
    spec_sp: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(doc_sp, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    assert verify_pr_service_emitter_spec(spec_sp, runner=_ok, cache_path=spaced_cache) is not None
    clear_pr_service_runtime_probe_cache()
    assert verify_pr_service_emitter_spec(spec_sp, runner=_ok, cache_path=spaced_cache) is not None
    assert calls == 1  # cached across ticks
    (spaced_root / "current-version").write_text("0.12.0-dev1\n", encoding="utf-8")
    clear_pr_service_runtime_probe_cache()
    with pytest.raises(RegistrarError, match="upgrade agent-pull-requests"):
        verify_pr_service_emitter_spec(spec_sp, runner=_fail, cache_path=spaced_cache)
    assert calls == 2

    # 2. Malformed shell-escaped _root= -> unresolved selection -> MUST skip caching every tick.
    bad_launcher = tmp_path / "apr-bad-quote"
    bad_launcher.write_text('#!/usr/bin/env bash\n_root="/unclosed/quote\nexec true\n', encoding="utf-8")
    bad_launcher.chmod(0o755)
    bad_cache = tmp_path / "bad.caps.json"
    doc_bad = _sample_declaration()
    doc_bad["pr_service"]["apr_command"] = str(bad_launcher)
    spec_bad: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(doc_bad, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    calls = 0
    assert verify_pr_service_emitter_spec(spec_bad, runner=_ok, cache_path=bad_cache) is not None
    assert verify_pr_service_emitter_spec(spec_bad, runner=_ok, cache_path=bad_cache) is not None
    assert calls == 2 and not bad_cache.exists()

    # 3. Shipped namespaced payload launcher (invoke-payload-runtime) -> bound to namespaced pluginRoot.
    payload_root = tmp_path / "payload"
    (payload_root / "bin").mkdir(parents=True)
    (payload_root / "plugin.json").write_text('{"name": "agent-pull-requests"}', encoding="utf-8")
    ns_launcher = payload_root / "bin" / "agent-pull-requests"
    ns_launcher.write_text("#!/usr/bin/env bash\nexec invoke-payload-runtime.sh\n", encoding="utf-8")
    ns_launcher.chmod(0o755)

    ns_root = tmp_path / "namespaced-root"
    (ns_root / "versions" / "0.13.0-dev1").mkdir(parents=True)
    (ns_root / "versions" / "0.12.0-dev1").mkdir(parents=True)
    (ns_root / "current-version").write_text("0.13.0-dev1\n", encoding="utf-8")
    (ns_root / "last-known-good").write_text("0.13.0-dev1\n", encoding="utf-8")
    ns_cache = tmp_path / "ns.caps.json"

    monkeypatch.setattr(
        "agent_dispatch.pr_reviewer_loops._resolve_namespaced_runtime_root",
        lambda _launcher, _env: ns_root,
    )
    doc_ns = _sample_declaration()
    doc_ns["pr_service"]["apr_command"] = str(ns_launcher)
    spec_ns: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(doc_ns, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    calls = 0
    assert verify_pr_service_emitter_spec(spec_ns, runner=_ok, cache_path=ns_cache) is not None
    clear_pr_service_runtime_probe_cache()
    assert verify_pr_service_emitter_spec(spec_ns, runner=_ok, cache_path=ns_cache) is not None
    assert calls == 1  # cached across ticks for unchanged namespaced slot
    # Roll back namespaced slot without touching ns_launcher -> immediately invalidates cache!
    (ns_root / "current-version").write_text("0.12.0-dev1\n", encoding="utf-8")
    clear_pr_service_runtime_probe_cache()
    with pytest.raises(RegistrarError, match="upgrade agent-pull-requests"):
        verify_pr_service_emitter_spec(spec_ns, runner=_fail, cache_path=ns_cache)
    assert calls == 2

    # Unresolved namespaced selection -> skips caching fail-closed.
    monkeypatch.setattr(
        "agent_dispatch.pr_reviewer_loops._resolve_namespaced_runtime_root",
        lambda _launcher, _env: None,
    )
    unresolved_cache = tmp_path / "unresolved-ns.caps.json"
    calls = 0
    assert verify_pr_service_emitter_spec(spec_ns, runner=_ok, cache_path=unresolved_cache) is not None
    assert verify_pr_service_emitter_spec(spec_ns, runner=_ok, cache_path=unresolved_cache) is not None
    assert calls == 2 and not unresolved_cache.exists()
    clear_pr_service_runtime_probe_cache()


def test_pr_service_assembled_installation_context_and_generated_app_binstubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover real assembled `_installation_context.resolve_context` (no mock on
    `_resolve_namespaced_runtime_root`), generated `runtime_application_binstubs`
    launchers (POSIX + .ps1 + .cmd), and relative `emitter.cwd` rebasing through
    `read_declaration_file_set()`."""
    import importlib.util
    import yaml
    from agent_dispatch import _installation_context as ic
    from agent_dispatch.pr_reviewer_loops import _resolve_namespaced_runtime_root
    from agent_dispatch.registrar_discovery import read_declaration_file_set

    clear_pr_service_runtime_probe_cache()
    full_doc = json.dumps(
        {
            "schema": PR_SERVICE_CAPABILITIES_SCHEMA,
            "version": 1,
            "capabilities": sorted(BASE_PR_SERVICE_CAPABILITIES | {STEER_RETAINED_CAPABILITY}),
        }
    )

    # 1. Real assembled _installation_context.resolve_context (no NameError from fragment import).
    payload_root = tmp_path / "real-payload"
    (payload_root / "bin").mkdir(parents=True)
    (payload_root / "plugin.json").write_text('{"name": "agent-pull-requests"}', encoding="utf-8")
    real_launcher = payload_root / "bin" / "agent-pull-requests"
    real_launcher.write_text("#!/usr/bin/env bash\nexec invoke-payload-runtime.sh\n", encoding="utf-8")
    real_launcher.chmod(0o755)
    expected_plugin_root = tmp_path / "resolved-ns-plugin-root"
    expected_plugin_root.mkdir()
    monkeypatch.setattr(ic, "resolve_context", lambda **_kw: {"pluginRoot": str(expected_plugin_root)})
    assert _resolve_namespaced_runtime_root(real_launcher, {}) == expected_plugin_root

    # 2. Generated runtime_application_binstubs (POSIX shell + .ps1 + .cmd) rollback coverage.
    repo_root = Path(__file__).resolve().parents[3]
    spec_mod = importlib.util.spec_from_file_location(
        "_test_rt_app_binstubs",
        repo_root / "libs" / "installer-engine" / "runtime_application_binstubs.py",
    )
    assert spec_mod is not None and spec_mod.loader is not None
    rt_binstubs = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(rt_binstubs)

    app_home = tmp_path / "app-home"
    app_root = app_home / ".agent-pull-requests"
    (app_root / "versions" / "0.13.0-dev1").mkdir(parents=True)
    (app_root / "versions" / "0.12.0-dev1").mkdir(parents=True)
    (app_root / "current-version").write_text("0.13.0-dev1\n", encoding="utf-8")
    generated = rt_binstubs.global_binstubs(
        "agent-pull-requests",
        "AGENT_PULL_REQUESTS_HOME",
        ".agent-pull-requests",
    )
    binstub_dir = tmp_path / "binstubs"
    binstub_dir.mkdir()
    for fname, content in generated.items():
        p = binstub_dir / fname
        p.write_text(content, encoding="utf-8")
        p.chmod(0o755)

    calls = 0

    def _ok(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(argv, 0, full_doc, "")

    def _fail(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(argv, 2, "", "unsupported")

    # 2a. POSIX generated launcher: caches on unchanged slot, invalidates on current-version rollback.
    monkeypatch.delenv("AGENT_PULL_REQUESTS_HOME", raising=False)
    doc_sh = _sample_declaration()
    doc_sh["pr_service"]["apr_command"] = str(binstub_dir / "agent-pull-requests")
    doc_sh["emitter"] = {"env": {"HOME": str(app_home)}}
    spec_sh: dict[str, Any] = dict(
        next(d for d in expand_reviewer_loop(resolve_extends(doc_sh, base_dir=tmp_path)) if d.kind == "emitter").spec
    )
    sh_cache = tmp_path / "sh.caps.json"
    assert verify_pr_service_emitter_spec(spec_sh, runner=_ok, cache_path=sh_cache) is not None
    clear_pr_service_runtime_probe_cache()
    assert verify_pr_service_emitter_spec(spec_sh, runner=_ok, cache_path=sh_cache) is not None
    assert calls == 1
    (app_root / "current-version").write_text("0.12.0-dev1\n", encoding="utf-8")
    clear_pr_service_runtime_probe_cache()
    with pytest.raises(RegistrarError, match="upgrade agent-pull-requests"):
        verify_pr_service_emitter_spec(spec_sh, runner=_fail, cache_path=sh_cache)
    assert calls == 2

    # 2b. Baked-root launcher & Windows .ps1/.cmd launchers: never fall through as direct -> skip caching fail-closed.
    baked_dir = tmp_path / "baked-binstubs"
    baked_dir.mkdir()
    baked_gen = rt_binstubs.global_binstubs(
        "agent-pull-requests",
        "AGENT_PULL_REQUESTS_HOME",
        ".agent-pull-requests",
        root=app_root,
    )
    (baked_dir / "agent-pull-requests").write_text(baked_gen["agent-pull-requests"], encoding="utf-8")
    (baked_dir / "agent-pull-requests").chmod(0o755)
    for target_launcher in (
        baked_dir / "agent-pull-requests",
        binstub_dir / "agent-pull-requests.ps1",
        binstub_dir / "agent-pull-requests.cmd",
    ):
        doc_w = _sample_declaration()
        doc_w["pr_service"]["apr_command"] = str(target_launcher)
        spec_w: dict[str, Any] = dict(
            next(d for d in expand_reviewer_loop(resolve_extends(doc_w, base_dir=tmp_path)) if d.kind == "emitter").spec
        )
        w_cache = tmp_path / f"{target_launcher.parent.name}-{target_launcher.name}.caps.json"
        calls = 0
        assert verify_pr_service_emitter_spec(spec_w, runner=_ok, cache_path=w_cache) is not None
        assert verify_pr_service_emitter_spec(spec_w, runner=_ok, cache_path=w_cache) is not None
        assert calls == 2 and not w_cache.exists()

    # 3. Relative emitter.cwd: "." rebased for BOTH emitter and synthesized evaluator via read_declaration_file_set().
    decl_dir = tmp_path / "repo-decl"
    decl_dir.mkdir()
    decl_file = decl_dir / "reviewer.yaml"
    rel_decl = _sample_declaration()
    rel_decl["pr_service"]["apr_command"] = "./bin/agent-pull-requests"
    rel_decl["emitter"] = {"cwd": "."}
    decl_file.write_text(yaml.safe_dump(rel_decl), encoding="utf-8")
    loaded = {d.kind: d for d in read_declaration_file_set(decl_file)}
    assert loaded["emitter"].spec["cwd"] == str(decl_dir.resolve())
    loaded_eval_spec = loaded["evaluator"].spec["evaluator_spec"]
    assert isinstance(loaded_eval_spec, dict)
    assert loaded_eval_spec["cwd"] == str(decl_dir.resolve())
    clear_pr_service_runtime_probe_cache()


def test_queue_relevance_snapshot_carries_payload_inline_for_pr_reviewer_checks(
    tmp_path: Path,
) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    descriptor = json.dumps(
        {
            "kind": "pr-reviewer-action",
            "version": 1,
            "identity": {
                "namespace": "ns-1",
                "provider": "gitea",
                "endpoint": "https://forge.example",
                "account": "bot-reviewer",
                "repo": "owner/project",
            },
            "reviewer": "bot-reviewer",
            "pr_number": 55,
            "action": "initial_verdict",
            "reason": "author_create",
            "candidate": {"head": "a" * 40, "base": "b" * 40},
            "cause": {"event_id": "ev-1", "since": 1000},
            "observed_at": 1000,
            "expires_at": 2800,
        }
    )
    task = queue.create(
        title="Review owner/project#55: initial_verdict",
        prompt="Follow charter",
        repo="forge.example/owner/project",
        labels=["repo-charter-review", "pr-review"],
        dedup_key="pr-review:abc",
        payload_inline=descriptor,
        source="pr-service",
        origin_ref="repo-charter-review-source",
    )
    task_id = str(getattr(task, "id"))
    snap = queue.relevance_snapshot(task_id)
    assert snap["payload_inline"] == descriptor
    assert snap["dedup_key"] == "pr-review:abc"

    # End-to-end check: queue-generated snapshot feeds directly into agent-pull-requests check_retained_tasks().
    from agent_pull_requests.master_emitter_lifecycle import (
        ReviewerLifecycleScope,
        check_retained_tasks,
    )

    class _Master:
        def query(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "identity": json.loads(descriptor)["identity"],
                "inventory": {"outcome": "complete", "observed_at": 1500, "pages": 1},
                "pulls": [{"number": 55, "observed_at": 1500, "facts": {"pr_state": "closed", "merged": True}}],
            }

    res = check_retained_tasks(
        _Master(),
        ReviewerLifecycleScope(target="project", reviewer="bot-reviewer"),
        {"version": 1, "tasks": [{"receipt": {"task_id": task_id}, "snapshot": snap}]},
        clock=lambda: 1600.0,
    )
    assert res["observations"][0]["task_id"] == task_id
    assert res["observations"][0]["verdict"] == "obsolete"
