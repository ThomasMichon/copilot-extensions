"""External PR bodies preserve managed attribution policy without provider access."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from pathlib import Path
import json
from typing import Any

import pytest

from agent_worktrees import attribution_prepare_cli as cli
from agent_worktrees import config as cfg, git_ops, pr_creation_state, pr_publication_state, pr_publish, root_chain, tracking
from agent_worktrees.providers import attribution
from agent_worktrees.providers.base import PRScope, PullResult
from agent_worktrees.providers.gitea import GiteaProvider
from agent_worktrees.worktree_machine_identity import WorktreeMachineIdentity

pytestmark = [
    pytest.mark.guard,
    pytest.mark.contract("agent_worktrees.attribution_prepare"),
]


def fixture(
    mode: str | bool = "codename", source: str = "built-in", explicit: bool = False,
) -> tuple[tracking.WorktreeRecord, Any]:
    record = tracking.parse_record_data({
        "worktree_id": "private-tree", "branch": "worktree/private-tree", "repo": "fixture",
        "machine": "private-machine", "platform": "linux",
        "codename": "bolted-circuit", "codename_source": source,
        "worktree_path": "fixture-root", "sessions": [],
    }, path=Path("fixture-root.yaml"))
    record.machine, record.platform = "private-machine", "linux"
    record.machine_identity = WorktreeMachineIdentity("private-machine", "linux", "private-machine")
    repository = SimpleNamespace(pr=SimpleNamespace(
        source_attribution=mode, source_attribution_configured=explicit,
    ))
    config = SimpleNamespace(default_repo=repository, repos={"fixture": repository})
    return record, config


@pytest.mark.parametrize("registration", ["ordinary", "alias", "duplicate"])
def test_explicit_comment_producer_resolves_actual_record_without_ambient_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, registration: str,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    registered = root
    if registration == "alias":
        registered = tmp_path / "source-alias"
        try:
            registered.symlink_to(root, target_is_directory=True)
        except OSError:
            pytest.skip("directory alias creation unavailable")
    record = {
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "fixture",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(registered),
        "codename": "bolted-circuit", "codename_source": "built-in", "sessions": [],
    }
    (state / "worktrees/selected.yaml").write_text(json.dumps(record), encoding="utf-8")
    if registration == "duplicate":
        (state / "worktrees/other.yaml").write_text(json.dumps({
            **record, "worktree_id": "other", "branch": "worktree/other", "codename": "another-handle",
        }), encoding="utf-8")
    _, config = fixture()
    config.repo_name = "fixture"
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: state)
    monkeypatch.chdir(tmp_path)
    if registration == "duplicate":
        with pytest.raises(ValueError, match="ambiguous"):
            cli.resolve_comment_origin(root, config)
        return
    assert cli.resolve_comment_origin(root, config)["origin"] == {"codename": "bolted-circuit"}
    with pytest.raises(ValueError, match="differs from its managed source"):
        cli.resolve_comment_origin(nested, config)
    with pytest.raises(ValueError, match="explicit managed producer"):
        cli.resolve_comment_origin(Path("source"), config)


@pytest.mark.parametrize("tag", ["physical-host", "custom-guest"])
def test_tuple_tag_privacy_covers_both_physical_and_execution_names(tag: str) -> None:
    record, config = fixture()
    record.machine, record.platform = "physical-host", "wsl"
    record.machine_identity = WorktreeMachineIdentity("physical-host", "wsl", "custom-guest")
    with pytest.raises(ValueError, match="private source"):
        cli.prepare("", record, config, head="", tag=tag)


def test_external_body_uses_existing_root_identity_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record, config = fixture()
    calls: list[tuple[str, object, object, str]] = []

    def marker(name: str, actual: object, settings: object, head: str) -> str:
        calls.append((name, actual, settings, head))
        return attribution.build_codename_marker(name, root="curious-toolbox", identity="opaque-token")

    monkeypatch.setattr(root_chain, "build_codename_marker_with_root", marker)
    result = cli.prepare("Authored body\n<!-- agent-worktrees:source machine=stale -->",
                         record, config, head="head", tag="control-harness")
    assert calls == [("bolted-circuit", record, config, "head")]
    assert result["attributed"]
    assert "private-machine" not in str(result) and "private-tree" not in str(result)
    assert result["body"].count("agent-worktrees:source") == 1
    assert "Attribution: control-harness" in result["body"]
    assert cli.prepare(result["body"], record, config, head="head", tag="control-harness") == result


@pytest.mark.parametrize("mode,omit", [(False, False), ("codename", True)])
def test_optout_strips_stale_marker_and_does_not_emit_tag(mode: str | bool, omit: bool) -> None:
    record, config = fixture(mode)
    result = cli.prepare("Body\n<!-- agent-worktrees:source machine=old -->",
                         record, config, head="", omit=omit, tag="control-harness")
    assert result == {"version": 1, "body": "Body", "marker": "", "attributed": False}


@pytest.mark.parametrize("source,explicit", [("unknown", True), ("custom", False)])
def test_unreviewed_codename_is_never_downgraded_to_raw(source: str, explicit: bool) -> None:
    record, config = fixture(source=source, explicit=explicit)
    with pytest.raises(ValueError, match="provenance"):
        cli.prepare("", record, config, head="")


@pytest.mark.parametrize("tag", ["private-machine", "private-tree", "line\nbreak", "<!--raw-->"])
def test_invalid_or_private_tag_is_refused(tag: str) -> None:
    record, config = fixture()
    with pytest.raises(ValueError, match="tag"):
        cli.prepare("", record, config, head="", tag=tag)


def test_explicit_raw_mode_preserves_existing_contract() -> None:
    record, config = fixture(True)
    record.sessions = [
        tracking.SessionEntry(session_id="fixture-live", started_at="past", ended_at=None),
        tracking.SessionEntry(session_id="fixture-ended", started_at="past", ended_at="past"),
    ]
    result = cli.prepare("", record, config, head="abc")
    assert attribution.parse_marker(result["marker"]) == {
        "worktree": "private-tree", "machine": "private-machine",
        "session": "fixture-live", "head": "abc",
    }
    record.sessions[0].ended_at = "past"
    marker = attribution.parse_marker(cli.prepare("", record, config, head="abc")["marker"])
    assert marker is not None and marker["session"] == "fixture-ended"


@pytest.mark.parametrize("head,returncode", [("a" * 40, 0), ("a" * 8, 1), ("0" * 40, 1)])
def test_recovery_marker_uses_only_the_proven_opening_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
    head: str, returncode: int,
) -> None:
    record, config = fixture(True)
    record.worktree_path = str(tmp_path)
    config.repo_name = "fixture"
    url = "https://forge.example.test/example/app/pulls/7"
    record.prs.append(tracking.PRRecord(
        state="open", repo="example/app", provider="gitea", number=7, url=url,
        attribution_mode="true", attribution_explicit=True,
        creation={
            "opening_policy": "plaintext",
            "unattributed_opening_head": "a" * 40,
            "opening_number": "7", "opening_url": url, "opening_worktree": "private-tree",
            "opening_machine": "private-machine",
            "opening_marker_state": "absent",
        },
    ))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cfg, "load_config", lambda *a: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a: tmp_path)
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *a, **k: record.worktree_id)
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *a, **k: record)
    monkeypatch.setattr(git_ops, "git", lambda *a, **k: pytest.fail("current checkout is not opening evidence"))
    args = argparse.Namespace(config=None, body_file=None, tag=None, omit_source=False,
                              json=True, recovery_opening_head=head, recovery_repo="example/app",
                              recovery_number=7)
    assert cli.cmd_attribution_prepare(args) == returncode
    result = json.loads(capfd.readouterr().out)
    if returncode == 0:
        assert attribution.parse_marker(result["marker"]) == {
            "worktree": "private-tree", "machine": "private-machine", "head": head,
        }
        record.prs[0].number = args.recovery_number = 8
        record.prs[0].url = "https://forge.example.test/example/app/pulls/8"
        assert cli.cmd_attribution_prepare(args) == 1
        assert "PR-specific plaintext policy" in capfd.readouterr().out
        record.prs[0].number = args.recovery_number = 7
        record.prs[0].url = url
        record.prs[0].creation["opening_observed_head"] = "b" * 40
        assert cli.cmd_attribution_prepare(args) == 1
        assert "PR-specific plaintext policy" in capfd.readouterr().out
        record.prs[0].creation.pop("opening_observed_head")
        record.prs[0].creation["opening_marker_state"] = "present-or-invalid"
        assert cli.cmd_attribution_prepare(args) == 1
        assert "PR-specific plaintext policy" in capfd.readouterr().out
        record.prs[0].creation = {}
        assert cli.cmd_attribution_prepare(args) == 1
        assert "PR-specific plaintext policy" in capfd.readouterr().out
    else:
        assert "marker" not in result


@pytest.mark.parametrize("observed_head,stored_body", [
    ("a" * 40, "original description"),
    ("b" * 40, "original description"),
    ("a" * 40, "<!-- agent-worktrees:source worktree=fixture machine=worker head=" + "a" * 40 + " -->"),
    ("a" * 40, None),
])
def test_unattributed_create_receipt_is_retained_only_for_the_acknowledged_opening_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, observed_head: str, stored_body: str | None,
) -> None:
    from machine_transport import LocalExecutionContext
    from agent_worktrees import record_reporting

    record, config = fixture(True)
    record.worktree_path = str(tmp_path)
    config.repo_name = record.repo
    target = tracking.PRRecord(state="creating", branch="topic", repo="example/app", provider="gitea",
                               attribution_mode="true", attribution_explicit=True)
    record.prs.append(target)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a: tmp_path)
    context = LocalExecutionContext("host", "opening-machine", "linux", "opening-machine")
    monkeypatch.setattr(record_reporting, "local_context", lambda *a: context)
    tracking.save_record(record, tmp_path / "private-tree.yaml")
    assert record.execution_machine == "opening-machine"
    url = "https://forge.example.test/example/app/pulls/7"
    provider = GiteaProvider()
    monkeypatch.setattr(provider, "_curl", lambda *a, **k: (201, json.dumps({
        "number": 7, "html_url": url, "head": {"sha": observed_head}, "body": stored_body,
    })))
    pull = provider.create_pull(
        PRScope("example/app", "topic", "dev", "Title", api_base="https://forge.example.test"),
        token="synthetic-fixture",
    )
    context = LocalExecutionContext("host", "renamed-machine", "linux", "renamed-machine")
    pr_publication_state.persist_pull(
        config, record, target, pull, head_sha="a" * 40, marker_published=True, session="",
    )
    saved = tracking.load_record(record.yaml_path)
    assert saved is not None and saved.execution_machine == "renamed-machine"
    assert saved.prs[0].attribution_head == "a" * 40
    receipt = saved.prs[0].creation
    expected = {
        "opening_number": "7", "opening_url": url, "opening_policy": "plaintext",
        "opening_worktree": record.worktree_id, "opening_machine": "opening-machine",
        "opening_observed_head": observed_head,
        "opening_marker_state": (
            "absent" if stored_body == "original description" else "present-or-invalid" if stored_body else "unknown"
        ),
    }
    if observed_head == "a" * 40 and stored_body == "original description":
        expected["unattributed_opening_head"] = observed_head
    assert receipt == expected


def test_legacy_recovery_peer_binds_original_numbered_receipt_to_prepublication_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    record, config = fixture(True)
    record.worktree_path = str(tmp_path)
    config.repo_name = record.repo
    path = tmp_path / "private-tree.yaml"
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a: tmp_path)
    tracking.save_record(record, path)
    record = tracking.load_record(path)
    settings = cfg.PRConfig(enabled=True, provider="gitea", api_base="https://forge.example.test")
    target = tracking.PRRecord(state="creating", branch="topic", repo="example/app", provider="gitea")
    tracking.stamp_frozen_attribution(target, attribution=True, explicit=True)
    record.prs.append(target)
    monkeypatch.setattr(pr_publish, "push_identity", lambda *a, **k: "fixture-push-identity")
    pr_creation_state.reserve(record, target, "origin", settings)
    tracking.save_record(record, path)
    opening = "a" * 40
    pr_creation_state.start_publication(
        record, target, remote="origin", source_ref=record.branch, head_sha=opening, base_sha="b" * 40,
    )
    url = "https://forge.example.test/example/app/pulls/7"
    pr_publication_state.persist_pull(
        config, record, target, PullResult(url=url, number=7),
        head_sha=opening, marker_published=True, session="",
    )
    record = tracking.load_record(path)
    for key in ("opening_policy", "opening_number", "opening_url", "opening_worktree",
                "opening_machine", "opening_marker_state"):
        record.prs[0].creation.pop(key, None)
    receipt = tmp_path / "creation.json"
    original = {
        "success": True, "pr_opened": True, "provider": "gitea", "repo": "example/app", "number": 7,
        "url": url, "worktree_id": record.worktree_id, "branch": "topic", "head_sha": opening,
    }
    receipt.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cfg, "load_config", lambda *a: config)
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *a, **k: record.worktree_id)
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *a, **k: record)
    args = argparse.Namespace(config=None, body_file=None, tag=None, omit_source=False, json=True,
                              recovery_opening_head=opening, recovery_repo="example/app",
                              recovery_number=7, recovery_creation_receipt=receipt)
    assert cli.cmd_attribution_prepare(args) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["opening_plaintext"] is True
    assert attribution.parse_marker(result["marker"]) == {
        "head": opening, "worktree": record.worktree_id, "machine": record.machine,
    }
    receipt.write_text(json.dumps({**original, "number": 8}), encoding="utf-8")
    assert cli.cmd_attribution_prepare(args) == 1
    assert "PR-specific plaintext policy" in capfd.readouterr().out


def test_empty_tagged_body_has_no_leading_blank_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    record, config = fixture()
    monkeypatch.setattr(
        root_chain, "build_codename_marker_with_root",
        lambda *args: attribution.build_codename_marker("bolted-circuit"),
    )
    assert cli.prepare("", record, config, head="", tag="control-harness")["body"].startswith(
        "Attribution: control-harness\n",
    )


def test_real_lazy_dispatch_exposes_provider_neutral_command(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    result = subprocess.run(
        [sys.executable, "-c",
         "from agent_worktrees.__main__ import _dispatch_lazy;"
         "_dispatch_lazy('attribution-prepare',['attribution-prepare','--help'])"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--body-file" in result.stdout and "--omit-source" in result.stdout
    assert "--tag" in result.stdout


def test_shipped_attribution_command_reads_committed_policy_with_pinned_git(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess
    import sys

    qualified = shutil.which("git")
    assert qualified is not None
    git = str(Path(qualified).resolve())
    root, home = tmp_path / "source", tmp_path / "home"
    policy = root / ".copilot-extensions/agent-worktrees/config.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text('pr:\n  source_attribution: true\n', encoding="utf-8")
    state = home / ".producer"
    (state / "worktrees").mkdir(parents=True)
    config = state / "config.yaml"
    config.write_text(json.dumps({
        "repo_name": "producer", "repos": {"producer": {"anchor": str(root), "worktree_root": str(root)}},
    }), encoding="utf-8")
    head = "a" * 40
    url = "https://forge.example.test/example/app/pulls/7"
    (state / "worktrees/selected.yaml").write_text(json.dumps({
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "producer",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(root),
        "prs": [{"number": 7, "repo": "example/app", "provider": "gitea", "state": "open", "url": url,
                 "attribution_mode": "true", "attribution_explicit": True, "creation": {
                     "opening_machine": "fixture-machine", "opening_policy": "plaintext", "opening_number": "7",
                     "opening_url": url, "opening_worktree": "selected", "opening_marker_state": "absent",
                     "opening_observed_head": head,
                 }}],
    }), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AGENT_GIT_", "PYTHON", "COPILOT_EXTENSIONS_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), AGENT_HOME=str(home), GIT_CONFIG_NOSYSTEM="1")
    for args in (
        ["init", "--template=", "-b", "main"], ["add", "."],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture policy"],
        ["update-ref", "refs/remotes/origin/main", "HEAD"], ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
    ):
        subprocess.run([git, *args], cwd=root, env=env, check=True, capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    policy.unlink()  # The policy must be read from the committed local ref, not the working tree.
    shadow = root / ("git.exe" if os.name == "nt" else "git")
    shadow.write_text("not a valid executable", encoding="utf-8")
    shadow.chmod(0o700)
    env.update(AGENT_GIT_EXECUTABLE=git, GIT_NO_LAZY_FETCH="1", NoDefaultCurrentDirectoryInExePath="1",
               PATH=str(root) + os.pathsep + str(Path(git).parent))
    process = subprocess.run(
        [sys.executable, "-I", "-m", "agent_worktrees", "--project", "producer",
         "attribution-prepare", "--config", str(config), "--json",
         "--recovery-opening-head", head, "--recovery-number", "7", "--recovery-repo", "example/app"],
        cwd=root, env=env, capture_output=True, text=True, timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.returncode == 0, (process.stdout, process.stderr)
    assert json.loads(process.stdout)["opening_plaintext"] is True


def test_cli_error_is_explicit_and_tag_output_is_not_discarded(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    import argparse

    record, config = fixture()
    config.repo_name = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda path: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name: Path("fixture"))
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *args, **kwargs: "fixture")
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *args, **kwargs: None)
    args = argparse.Namespace(config=None, body_file=None, tag="control-harness",
                              omit_source=False, json=True)
    assert cli.cmd_attribution_prepare(args) == 1
    assert "managed source worktree" in capfd.readouterr().out
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *args, **kwargs: record)
    def git(*args: object, **kwargs: object) -> SimpleNamespace:
        assert kwargs["cwd"] == str(Path(record.worktree_path).resolve())
        assert kwargs["isolated_repository"] is True
        return SimpleNamespace(stdout="head")

    monkeypatch.setattr(git_ops, "git", git)
    monkeypatch.setattr(
        root_chain, "build_codename_marker_with_root",
        lambda *args: attribution.build_codename_marker("bolted-circuit"),
    )
    args.json = False
    assert cli.cmd_attribution_prepare(args) == 0
    text = capfd.readouterr().out
    assert "Attribution: control-harness" in text and "codename=bolted-circuit" in text


def test_nested_repository_head_does_not_replace_source_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import subprocess

    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    heads = []
    for root, message in ((source, "source"), (nested, "nested")):
        subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=Fixture",
             "-c", "user.email=fixture@example.invalid", "commit", "--quiet",
             "--allow-empty", "-m", message],
            check=True, capture_output=True,
        )
        heads.append(subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                            text=True).strip())
    record, config = fixture(True)
    config.repo_name = "fixture"
    record.worktree_path = str(source)
    monkeypatch.chdir(nested)
    monkeypatch.setenv("GIT_DIR", str(nested / ".git"))
    monkeypatch.setattr(cfg, "load_config", lambda path: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name: tmp_path)
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *args, **kwargs: "fixture")
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *args, **kwargs: record)
    args = argparse.Namespace(config=None, body_file=None, tag=None, omit_source=False, json=False)
    assert cli.cmd_attribution_prepare(args) == 0
    marker = attribution.parse_marker(capfd.readouterr().out)
    assert marker is not None and marker["head"] == heads[0]
    assert heads[0] != heads[1]


@pytest.mark.parametrize("mode,visibility,privacy,raw", [
    ("codename", "public", "public", False),
    ("codename", "internal", "public", False),
    (True, "public", "public", False),
    (True, "internal", "internal", True),
])
def test_comment_origin_is_distinct_compact_and_public_safe(
    mode: str | bool, visibility: str, privacy: str, raw: bool,
) -> None:
    record, config = fixture(mode, explicit=True)
    result = cli.prepare_comment_origin(record, config, visibility=visibility)
    assert result == {
        "protocol": "agent-worktrees.comment-origin/v1", "privacy": privacy,
        "origin": {"codename": "bolted-circuit", **({"worktree": "private-tree"} if raw else {})},
        "effects": "none",
    }
    assert "agent-worktrees:source" not in str(result)
    assert "private-machine" not in str(result) and "session" not in str(result)
    if not raw:
        assert "private-tree" not in str(result)
    assert record.codename == "bolted-circuit"


def test_anonymous_comment_origin_never_invents_or_exposes_identity() -> None:
    record, config = fixture(False)
    record.codename = None
    for visibility in ("public", "internal"):
        result = cli.prepare_comment_origin(record, config, visibility=visibility)
        assert result["privacy"] == "anonymous" and result["origin"] is None
        assert "private-tree" not in str(result)


def test_raw_private_optin_does_not_authorize_custom_codename_on_public_comment() -> None:
    record, config = fixture(True, source="custom", explicit=True)
    with pytest.raises(ValueError, match="provenance"):
        cli.prepare_comment_origin(record, config)
    assert cli.prepare_comment_origin(record, config, visibility="internal")["origin"] == {
        "codename": "bolted-circuit", "worktree": "private-tree",
    }
    config.default_repo.pr.source_attribution = "codename"
    assert cli.prepare_comment_origin(record, config)["origin"] == {"codename": "bolted-circuit"}


@pytest.mark.parametrize("source,explicit", [("unknown", True), ("custom", False)])
def test_comment_origin_refuses_unqualified_codename_without_raw_fallback(
    source: str, explicit: bool,
) -> None:
    record, config = fixture(source=source, explicit=explicit)
    with pytest.raises(ValueError, match="provenance"):
        cli.prepare_comment_origin(record, config)


def test_comment_origin_rejects_unsafe_raw_stamp_without_echoing_it() -> None:
    record, config = fixture(True)
    record.worktree_id = "private/path\ninjected"
    with pytest.raises(ValueError, match="stamp is not supported") as failure:
        cli.prepare_comment_origin(record, config, visibility="internal")
    assert "private/path" not in str(failure.value)
    assert cli.prepare_comment_origin(record, config)["origin"] == {"codename": "bolted-circuit"}


def test_real_comment_origin_handler_uses_owner_record_without_git_vault_or_provider(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import json

    record, config = fixture(True)
    config.repo_name = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda path: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name: Path("fixture"))
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *args, **kwargs: "fixture")
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *args, **kwargs: record)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("compact comment origin must not acquire head, lineage or identity keys")

    monkeypatch.setattr(git_ops, "git", forbidden)
    monkeypatch.setattr(root_chain, "build_codename_marker_with_root", forbidden)
    args = argparse.Namespace(config=None, body_file=None, tag=None, omit_source=False,
                              json=True, comment_origin=True, visibility=None)
    assert cli.cmd_attribution_prepare(args) == 0
    assert json.loads(capfd.readouterr().out)["origin"] == {"codename": "bolted-circuit"}
    for field, value in (("body_file", Path("not-read.md")), ("tag", "tag"), ("omit_source", True)):
        conflicting = argparse.Namespace(**{**vars(args), field: value})
        assert cli.cmd_attribution_prepare(conflicting) == 1
        assert "cannot compose" in capfd.readouterr().out
    args.comment_origin = False
    args.visibility = "public"
    assert cli.cmd_attribution_prepare(args) == 1
    assert "requires comment-origin" in capfd.readouterr().out


def test_real_lazy_dispatch_declares_comment_mode_and_rejects_abbreviated_flag(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    script = (
        "from agent_worktrees.__main__ import _dispatch_lazy;"
        "raise SystemExit(_dispatch_lazy('attribution-prepare',"
        "['attribution-prepare',*__import__('sys').argv[1:]]))"
    )
    help_result = subprocess.run(
        [sys.executable, "-c", script, "--help"], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=20,
    )
    assert help_result.returncode == 0 and "--comment-origin" in help_result.stdout
    assert "--visibility" in help_result.stdout
    typo = subprocess.run(
        [sys.executable, "-c", script, "--comment-o"], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=20,
    )
    assert typo.returncode == 2 and "unrecognized arguments" in typo.stderr


def test_actual_comment_origin_composes_through_independent_profile_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import json
    import os
    import subprocess
    import sys

    record, config = fixture(True)
    config.repo_name = "fixture"
    monkeypatch.setattr(cfg, "load_config", lambda path: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name: Path("fixture"))
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", lambda *args, **kwargs: "fixture")
    monkeypatch.setattr(tracking, "load_record_by_id", lambda *args, **kwargs: record)
    args = argparse.Namespace(config=None, body_file=None, tag=None, omit_source=False,
                              json=True, comment_origin=True, visibility=None)
    assert cli.cmd_attribution_prepare(args) == 0
    origin = json.loads(capfd.readouterr().out)
    repo = tmp_path / "target"
    (repo / ".copilot-extensions" / "ai-attribution").mkdir(parents=True)
    (repo / ".copilot-extensions" / "ai-attribution" / "config.json").write_text(json.dumps({
        "version": 1, "rules": [{"header": "[Selected profile] "}],
    }))
    payload = {
        "draft": "Selected reply.", "source": origin,
        "context": {"domain": "forge", "visibility": "public", "activity": "reply", "required": True},
        "comment_id": "11111111-1111-4111-8111-111111111111",
        "write_id": "22222222-2222-4222-8222-222222222222",
    }
    script = Path(__file__).resolve().parents[2] / "ai-attribution" / "scripts" / "comment_preparation.py"
    env = {**os.environ, "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"), "APPDATA": str(tmp_path / "config"),
           "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": ""}
    result = subprocess.run(
        [sys.executable, str(script), "--repo", str(repo)], input=json.dumps(payload),
        env=env, capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    prepared = json.loads(result.stdout)
    assert prepared["body"].startswith("[Selected profile] Selected reply.")
    assert prepared["identity"]["source"] == origin
    assert prepared["body"].count("<!-- agent-comment:v1") == 1
    assert "cn=bolted-circuit" in prepared["body"]
    assert "private-tree" not in prepared["body"] and "agent-worktrees:source" not in prepared["body"]
    assert prepared["effects"] == "none"


def _comment_args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    cli.add_parsers(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["attribution-prepare", *argv])


def test_origin_discovery_uses_real_front_door_without_source_or_configuration(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (
        "from agent_worktrees import attribution_prepare_cli as c;"
        "from agent_worktrees.__main__ import main;"
        "exec('def forbidden(*args, **kwargs):\\n raise AssertionError(\"source discovery\")');"
        "c.cfg.load_config=forbidden;c.tracking.list_records=forbidden;"
        "c.tracking.find_worktree_id_by_cwd=forbidden;c.git_ops.git=forbidden;"
        "raise SystemExit(main(['attribution-prepare','--comment-origin','--capabilities']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "schema": "agent-worktrees.comment-origin-capabilities", "version": 1,
        "origin_protocol": cli.COMMENT_ORIGIN_PROTOCOL,
        "capabilities": ["explicit_source_root"], "effects": "none",
    }


@pytest.mark.parametrize("registration", [
    "ordinary", "alias", "duplicate", "nested", "relative", "withdrawn", "private",
])
def test_explicit_origin_parser_uses_exact_owner_not_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capfd: pytest.CaptureFixture[str], registration: str,
) -> None:
    root = tmp_path / "source"
    nested = root / "nested"
    nested.mkdir(parents=True)
    selected = root
    if registration == "alias":
        selected = tmp_path / "alias"
        try:
            selected.symlink_to(root, target_is_directory=True)
        except OSError:
            pytest.skip("directory alias creation unavailable")
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    record: dict[str, object] = {
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "fixture",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(selected),
        "codename": "bolted-circuit",
        "codename_source": "custom" if registration == "private" else "built-in",
        "sessions": [],
    }
    original = json.dumps(record)
    path = state / "worktrees/selected.yaml"
    path.write_text(original, encoding="utf-8")
    if registration == "duplicate":
        (state / "worktrees/other.yaml").write_text(json.dumps({
            **record, "worktree_id": "other", "branch": "worktree/other",
        }), encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text('{"repo_name":"fixture"}', encoding="utf-8")
    if registration == "withdrawn":
        path.unlink()
    _, config = fixture()
    config.repo_name = "fixture"
    configs: list[tuple[object, object]] = []

    def load_config(path: object, *, project: object) -> Any:
        configs.append((path, project))
        return config

    monkeypatch.setattr(cfg, "load_config", load_config)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: state)
    monkeypatch.chdir(tmp_path)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("explicit origin must not use CWD, Git or source mutation")

    from agent_worktrees import __main__ as native

    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", forbidden)
    monkeypatch.setattr(tracking, "save_record", forbidden)
    monkeypatch.setattr(git_ops, "git", forbidden)
    monkeypatch.setattr(native, "_resolve_active_project", forbidden)
    requested = nested if registration == "nested" else Path("source") if registration == "relative" else root
    argv = [
        "attribution-prepare",
        "--comment-origin", "--source-root", str(requested),
        "--config", str(config_path), "--json",
    ]
    if registration == "alias":
        argv = ["attribution-prepare", "--comment-origin", f"--source-root={requested}",
                f"--config={config_path}", "--json"]
    refused = registration in {"duplicate", "nested", "relative", "withdrawn", "private"}
    assert native.main(argv) == (
        1 if refused else 0
    )
    result = json.loads(capfd.readouterr().out)
    if refused:
        assert "error" in result and "origin" not in result
    else:
        assert result["origin"] == {"codename": "bolted-circuit"}
    assert configs == [(config_path, "fixture")]
    if registration == "withdrawn":
        assert not path.exists()
    else:
        assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("argv", [
    ["--capabilities"],
    ["--source-root", "/source"],
    ["--comment-origin", "--capabilities", "--config", "/config"],
    ["--comment-origin", "--capabilities", "--source-root", "/source"],
    ["--comment-origin", "--capabilities", "--visibility", "public"],
    ["--comment-origin", "--capabilities", "--body-file", "unread.md"],
    ["--comment-origin", "--source-root", "/source"],
    ["--comment-origin", "--source-root", "/source", "--config", "relative.yaml"],
    ["--comment-origin", "--source-root", "/source", "--config", "/missing-config.yaml"],
])
def test_new_origin_modes_reject_ambiguous_or_ambient_inputs_before_resolution(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("invalid origin selection must refuse before owner reads")

    monkeypatch.setattr(cfg, "load_config", forbidden)
    monkeypatch.setattr(tracking, "find_worktree_id_by_cwd", forbidden)
    assert cli.cmd_attribution_prepare(_comment_args(*argv, "--json")) == 1
    assert "error" in json.loads(capfd.readouterr().out)


@pytest.mark.parametrize("repositories", [1, 2])
@pytest.mark.parametrize("ambient", ["none", "global", "active"])
def test_explicit_origin_uses_real_unnamed_config_without_ambient_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capfd: pytest.CaptureFixture[str], repositories: int, ambient: str,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (state / "worktrees/selected.yaml").write_text(json.dumps({
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "fixture",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(root),
        "codename": "bolted-circuit", "codename_source": "built-in", "sessions": [],
    }), encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text(json.dumps({
        "machine": "fixture-machine", "platform": "linux",
        "repos": {
            name: {"anchor": str(root)} for name in (
                ["fixture"] if repositories == 1 else ["fixture", "other"]
            )
        },
    }), encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))
    active = "unrelated" if ambient == "active" else None
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", active)
    global_config = home / "global.yaml"
    if ambient == "global":
        global_config.write_text('{"repo_name":"unrelated"}', encoding="utf-8")
    monkeypatch.setattr(cfg, "global_config_path", lambda: global_config)
    projects: list[str | None] = []

    def project_dir(name: str | None = None) -> Path:
        projects.append(name)
        return state

    monkeypatch.setattr(cfg, "project_dir", project_dir)
    monkeypatch.chdir(tmp_path)
    assert cli.cmd_attribution_prepare(_comment_args(
        "--comment-origin", "--source-root", str(root), "--config", str(config_path), "--json",
    )) == (0 if repositories == 1 else 1)
    result = json.loads(capfd.readouterr().out)
    if repositories == 1:
        assert result["origin"] == {"codename": "bolted-circuit"}
        assert "fixture" in projects
    else:
        assert "error" in result and "origin" not in result
    assert cfg.active_project() == active


def test_unresolved_selected_project_cannot_borrow_another_privacy_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "source"
    policy = root / ".copilot-extensions" / "agent-worktrees"
    policy.mkdir(parents=True)
    (policy / "config.yaml").write_text('{"pr":{"source_attribution":false}}', encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (state / "worktrees/selected.yaml").write_text(json.dumps({
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "producer",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(root),
        "codename": "bolted-circuit", "codename_source": "built-in", "sessions": [],
    }), encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text(json.dumps({
        "repo_name": "producer", "machine": "fixture-machine", "platform": "linux",
        "repos": {
            "producer": {},
            "other": {"anchor": str(other), "pr": {"source_attribution": "codename"}},
        },
    }), encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cfg, "global_config_path", lambda: home / "absent-global.yaml")
    monkeypatch.setattr(cfg, "_resolve_anchor_from_registry", lambda *args: "")
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: state)
    monkeypatch.chdir(tmp_path)
    assert cli.cmd_attribution_prepare(_comment_args(
        "--comment-origin", "--source-root", str(root), "--config", str(config_path), "--json",
    )) == 1
    result = json.loads(capfd.readouterr().out)
    assert "error" in result and "bolted-circuit" not in str(result)


@pytest.mark.parametrize("failure", ["unreadable", "invalid"])
def test_selected_privacy_read_failure_cannot_restore_default_attribution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capfd: pytest.CaptureFixture[str], failure: str,
) -> None:
    import builtins

    root = tmp_path / "source"
    policy = root / ".copilot-extensions" / "agent-worktrees"
    policy.mkdir(parents=True)
    policy_path = policy / "config.yaml"
    policy_path.write_text('{"pr":{"source_attribution":false}}', encoding="utf-8")
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (state / "worktrees/selected.yaml").write_text(json.dumps({
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "producer",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(root),
        "codename": "bolted-circuit", "codename_source": "built-in", "sessions": [],
    }), encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text(json.dumps({
        "repo_name": "producer", "machine": "fixture-machine", "platform": "linux",
        "repos": {"producer": {"anchor": str(root)}},
    }), encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cfg, "global_config_path", lambda: home / "absent-global.yaml")
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: state)
    monkeypatch.chdir(tmp_path)
    args = _comment_args(
        "--comment-origin", "--source-root", str(root), "--config", str(config_path), "--json",
    )
    assert cli.cmd_attribution_prepare(args) == 0
    assert json.loads(capfd.readouterr().out)["privacy"] == "anonymous"
    if failure == "invalid":
        policy_path.write_text("[", encoding="utf-8")
    else:
        original_open = builtins.open

        def unavailable(file: Any, *args: Any, **kwargs: Any) -> Any:
            if file == policy_path:
                raise PermissionError("selected policy unavailable")
            return original_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", unavailable)
    assert cli.cmd_attribution_prepare(args) == 1
    result = json.loads(capfd.readouterr().out)
    assert "error" in result and "bolted-circuit" not in str(result)


@pytest.mark.parametrize("selector", ["GIT_DIR", "GIT_COMMON_DIR"])
def test_actual_origin_policy_ignores_foreign_git_repository_selectors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capfd: pytest.CaptureFixture[str], selector: str,
) -> None:
    import os
    import subprocess

    root, other = tmp_path / "source", tmp_path / "other"
    clean_environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    for repository, anonymous in ((root, True), (other, False)):
        policy = repository / ".copilot-extensions" / "agent-worktrees"
        policy.mkdir(parents=True)
        (policy / "config.yaml").write_text(json.dumps({
            "pr": {"source_attribution": False if anonymous else "codename"},
        }), encoding="utf-8")
        for argv in (
            ["init", "--template=", "-b", "main"],
            ["add", ".copilot-extensions/agent-worktrees/config.yaml"],
            ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-m", "fixture policy"],
            ["update-ref", "refs/remotes/origin/main", "HEAD"],
            ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        ):
            subprocess.run(
                ["git", *argv], cwd=repository, env=clean_environment, check=True,
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    state = tmp_path / "project"
    (state / "worktrees").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    (state / "worktrees/selected.yaml").write_text(json.dumps({
        "worktree_id": "selected", "branch": "worktree/selected", "repo": "producer",
        "machine": "fixture-machine", "platform": "linux", "worktree_path": str(root),
        "codename": "bolted-circuit", "codename_source": "built-in", "sessions": [],
    }), encoding="utf-8")
    config_path = state / "config.yaml"
    config_path.write_text(json.dumps({
        "repo_name": "producer", "machine": "fixture-machine", "platform": "linux",
        "repos": {"producer": {"anchor": str(root)}},
    }), encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv(selector, str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cfg, "global_config_path", lambda: home / "absent-global.yaml")
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: state)
    monkeypatch.chdir(tmp_path)
    assert cli.cmd_attribution_prepare(_comment_args(
        "--comment-origin", "--source-root", str(root), "--config", str(config_path), "--json",
    )) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["privacy"] == "anonymous" and result["origin"] is None
