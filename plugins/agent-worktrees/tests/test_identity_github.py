"""Tests for the private GitHub repository PR-identity keyring carrier."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import (
    config as cfg,
    identity_github as gh_id,
    identity_github_cli as gh_cli,
    identity_marker,
    root_chain,
    tracking,
)


class _FakeGitHubServer:
    """In-memory fake for ``identity_github._gh_api_json``."""

    def __init__(self, *, private: bool = True, full_name: str = "octo/private-keys"):
        self.private = private
        self.full_name = full_name
        self.files: dict[str, tuple[bytes, str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.force_422 = False

    def __call__(
        self, host: str, endpoint: str, *, env: dict[str, str],
        method: str = "GET", payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        self.calls.append((method, endpoint))
        if endpoint == f"repos/{self.full_name}" and method == "GET":
            return 200, {"private": self.private, "full_name": self.full_name}
        prefix = f"repos/{self.full_name}/contents/"
        if endpoint.startswith(prefix):
            path = endpoint[len(prefix):]
            if method == "GET":
                if path not in self.files:
                    return 404, None
                raw, sha = self.files[path]
                return 200, {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                    "sha": sha,
                }
            if method == "PUT":
                if self.force_422:
                    return 422, None
                assert payload is not None
                existing = self.files.get(path)
                req_sha = payload.get("sha")
                if existing is None and req_sha is not None:
                    return 422, None
                if existing is not None and req_sha != existing[1]:
                    return 422, None
                raw = base64.b64decode(payload["content"])
                new_sha = f"sha-{len(self.calls)}"
                self.files[path] = (raw, new_sha)
                return 200, {"content": {"sha": new_sha}}
        return 404, None


@pytest.fixture
def isolated_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install_root = tmp_path / ".agent-worktrees"
    install_root.mkdir()
    monkeypatch.setattr(cfg, "install_dir", lambda: install_root)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.delenv(gh_id.REQUIRE_ENCRYPTED_ENV, raising=False)
    monkeypatch.setattr(gh_id, "_github_env", lambda repo, host: {})
    return install_root


def test_validation_rejects_invalid_repo_path_and_host() -> None:
    with pytest.raises(ValueError):
        gh_id.validate_repo("../escape")
    with pytest.raises(ValueError):
        gh_id.validate_repo("just-one-part")
    with pytest.raises(ValueError):
        gh_id.validate_key_path("/abs/path.json")
    with pytest.raises(ValueError):
        gh_id.validate_key_path("a/../b.json")
    with pytest.raises(ValueError):
        gh_id.validate_host("https://github.com")


def test_verify_private_repo_refuses_public_repository(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=False, full_name="octo/public-repo")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    with pytest.raises(gh_id.IdentityGitHubError, match="not private"):
        gh_id.verify_private_repo("octo/public-repo")


def test_setup_requires_explicit_first_owner_confirmation_and_creates_once(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)

    # Missing remote file without --initialize refuses
    with pytest.raises(gh_id.IdentityGitHubError, match="--initialize --confirm-first-owner"):
        gh_id.setup_github_identity("octo/private-keys")

    # --initialize alone without --confirm-first-owner refuses
    with pytest.raises(gh_id.IdentityGitHubError, match="both --initialize and --confirm-first-owner"):
        gh_id.setup_github_identity("octo/private-keys", initialize=True)

    # First owner creates keyring and populates local protected cache
    created = gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    assert created["key"] == "created"
    assert created["key_count"] == 1
    assert gh_id.settings_path().is_file()
    assert gh_id.cache_path().is_file()
    if os.name != "nt":
        assert (gh_id.cache_path().stat().st_mode & 0o777) == 0o600

    # Encrypt and decrypt using ZERO network calls (cache-only!)
    fake.calls.clear()
    payload = identity_marker.build_identity_payload(
        worktree_id="wt-1234", machine="work-box", project="demo", session="sess-1",
    )
    token = identity_marker.encrypt_identity_payload(payload)
    assert token is not None
    assert identity_marker.decrypt_identity_payload(token) == payload
    assert fake.calls == []

    # Second machine running setup reuses the existing key rather than creating a new one
    reused = gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    assert reused["key"] == "reused"
    assert reused["active_kid"] == created["active_kid"]


def test_key_rotation_preserves_old_token_decryption(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    first = gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    old_payload = identity_marker.build_identity_payload(worktree_id="wt-old", machine="host-a")
    old_token = identity_marker.encrypt_identity_payload(old_payload)
    assert old_token is not None

    rotated = gh_id.rotate_github_identity()
    assert rotated["rotated"] is True
    assert rotated["active_kid"] != first["active_kid"]
    assert rotated["key_count"] == 2

    new_payload = identity_marker.build_identity_payload(worktree_id="wt-new", machine="host-b")
    new_token = identity_marker.encrypt_identity_payload(new_payload)
    assert new_token is not None

    # Both old (prior key) and new (active key) tokens decrypt cleanly from cache
    fake.calls.clear()
    assert identity_marker.decrypt_identity_payload(old_token) == old_payload
    assert identity_marker.decrypt_identity_payload(new_token) == new_payload
    assert fake.calls == []


def test_configured_github_source_fails_closed_without_onedrive_fallback(
    isolated_install: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    # Put a separate legacy OneDrive key in place and delete the GitHub cache
    onedrive = tmp_path / "OneDrive"
    legacy = onedrive / "Apps" / "agent-worktrees" / "identity.key"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(base64.b64encode(b"\x55" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv("OneDrive", str(onedrive))
    gh_id.cache_path().unlink()

    # Must NOT fall back to the unrelated OneDrive key
    assert identity_marker.load_identity_keys() == ()
    assert identity_marker.load_identity_key() is None
    with pytest.raises(identity_marker.IdentityMarkerError, match="identity-github refresh"):
        identity_marker.decrypt_identity_payload("QVdJMQ" + "A" * 48)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits test")
def test_posix_cache_rejects_world_readable_permissions(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    os.chmod(gh_id.cache_path(), 0o644)
    assert gh_id.load_cached_github_keyring() is None


def test_require_encrypted_enforcement_blocks_silent_omission(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.setup_github_identity(
        "octo/private-keys",
        initialize=True,
        confirm_first_owner=True,
        require_encrypted=True,
    )
    # Remove cache so key is unavailable while require_encrypted=True
    gh_id.cache_path().unlink()

    record = tracking.WorktreeRecord(
        worktree_id="wt-strict-1234",
        branch="worktree/wt-strict-1234",
        worktree_path="/tmp/wt-strict-1234",
        repo="demo",
        machine="host-a",
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title="Strict encryption test",
        status="active",
        completed_at=None,
        codename="brisk-anvil-1234",
        codename_source="built-in",
    )
    fake_cfg = SimpleNamespace(repo_name="demo", machine="host-a")
    with pytest.raises(identity_marker.IdentityMarkerError, match="Encrypted PR attribution is required"):
        root_chain.build_codename_marker_with_root("brisk-anvil-1234", record, fake_cfg, head="a" * 40)

    # Once cache is refreshed, strict publish succeeds and embeds enc=
    gh_id.refresh_github_identity()
    marker = root_chain.build_codename_marker_with_root("brisk-anvil-1234", record, fake_cfg, head="a" * 40)
    assert "enc=" in marker


def test_concurrent_initialize_422_and_legacy_raw_key_parsing(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    fake.force_422 = True
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    with pytest.raises(gh_id.IdentityGitHubError, match="HTTP 422"):
        gh_id.setup_github_identity(
            "octo/private-keys", initialize=True, confirm_first_owner=True,
        )

    raw_key = b"\x42" * 32
    kid, parsed = gh_id.parse_keyring_bytes(base64.b64encode(raw_key))
    assert kid == "legacy"
    assert parsed == {"legacy": raw_key}


def test_env_require_encrypted_fails_closed_without_any_key(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    payload = identity_marker.build_identity_payload(worktree_id="wt-env-1", machine="host-a")
    with pytest.raises(identity_marker.IdentityMarkerError, match="Encrypted PR attribution is required"):
        identity_marker.encrypt_identity_payload(payload)


def test_cli_setup_status_verify_decode_roundtrip(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)

    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gh_cli.add_parsers(sub)

    args = parser.parse_args([
        "identity-github", "setup", "--repo", "octo/private-keys",
        "--initialize", "--confirm-first-owner", "--json",
    ])
    assert gh_cli.cmd_identity_github(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ready"] is True and out["key"] == "created"

    args = parser.parse_args(["identity-github", "status", "--json"])
    assert gh_cli.cmd_identity_github(args) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["ready"] is True and status["cache_ready"] is True

    args = parser.parse_args(["identity-github", "verify", "--json"])
    assert gh_cli.cmd_identity_github(args) == 0
    verify = json.loads(capsys.readouterr().out)
    assert verify["roundtrip"] is True and verify["cache_only"] is True

    payload = identity_marker.build_identity_payload(worktree_id="wt-cli-9999", machine="dev-box")
    token = identity_marker.encrypt_identity_payload(payload)
    marker = f"<!-- agent-worktrees:source codename=brisk-anvil-9999 enc={token} -->"
    args = parser.parse_args(["identity-github", "decode", marker, "--json"])
    assert gh_cli.cmd_identity_github(args) == 0
    decoded = json.loads(capsys.readouterr().out)
    assert decoded["worktree_id"] == "wt-cli-9999"
    assert decoded["machine"] == "dev-box"


def test_corrupted_policy_file_fails_closed_for_encryption_enforcement(
    isolated_install: Path,
) -> None:
    gh_id.settings_path().write_text("{corrupt-json", encoding="utf-8")
    assert gh_id.require_encrypted_configured() is True
    assert identity_marker.is_encrypted_identity_required() is True


def test_selected_account_without_token_refuses_ambient_auth(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from agent_worktrees import repo_accounts

    monkeypatch.setattr(repo_accounts, "account_for_remote", lambda remote: "expected-user")
    monkeypatch.setattr(
        gh_id, "run_cli",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", "no token"),
    )
    monkeypatch.undo()  # undo fixture's _github_env stub cleanly via re-patch
    monkeypatch.setattr(cfg, "install_dir", lambda: isolated_install)
    monkeypatch.setattr(repo_accounts, "account_for_remote", lambda remote: "expected-user")
    monkeypatch.setattr(
        gh_id, "run_cli",
        lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", "no token"),
    )
    with pytest.raises(gh_id.IdentityGitHubError, match="refusing ambient authentication"):
        gh_id._github_env("octo/private-keys", "github.com")


def test_compose_codename_body_enforces_strict_encryption_when_marker_skipped(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    with pytest.raises(identity_marker.IdentityMarkerError, match="Encrypted PR attribution is required"):
        root_chain.compose_codename_body("body", None, False, None, SimpleNamespace())


def test_cli_setup_refresh_rotate_reject_conflicting_key_override(
    isolated_install: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    override = tmp_path / "override.key"
    override.write_text(base64.b64encode(b"\x99" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(override))

    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    gh_cli.add_parsers(sub)

    for argv in (
        ["identity-github", "setup", "--repo", "octo/private-keys", "--initialize", "--confirm-first-owner", "--json"],
        ["identity-github", "refresh", "--json"],
        ["identity-github", "rotate", "--json"],
    ):
        args = parser.parse_args(argv)
        assert gh_cli.cmd_identity_github(args) == 1
        err = json.loads(capsys.readouterr().err)
        assert "conflicting identity overrides" in err["error"]
    assert fake.calls == []


def test_malformed_cache_null_repo_returns_none_and_does_not_bypass_strict(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True, require_encrypted=True,
    )
    gh_id.cache_path().write_text(
        json.dumps({"version": 1, "repo": None, "host": 123, "path": gh_id.DEFAULT_KEY_PATH}),
        encoding="utf-8",
    )
    assert gh_id.load_cached_github_keyring() is None
    assert identity_marker.load_identity_key() is None


def test_setup_preserves_existing_settings_on_failed_verify_and_keeps_strict_policy(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True, require_encrypted=True,
    )
    before_settings = gh_id.settings_path().read_text(encoding="utf-8")
    before_cache = gh_id.cache_path().read_text(encoding="utf-8")

    # Re-running setup without --require-encrypted preserves existing strict policy
    reused = gh_id.setup_github_identity("octo/private-keys")
    assert reused["require_encrypted"] is True

    # Failed candidate verification leaves prior cache and settings untouched
    fake2 = _FakeGitHubServer(private=True, full_name="octo/other-keys")
    fake2.files[gh_id.DEFAULT_KEY_PATH] = (gh_id.serialize_keyring("k1", {"k1": b"\x11" * 32}), "s1")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake2)
    monkeypatch.setattr(
        gh_id, "_verify_candidate_key",
        lambda key: (_ for _ in ()).throw(gh_id.IdentityGitHubError("probe failed")),
    )
    with pytest.raises(gh_id.IdentityGitHubError, match="probe failed"):
        gh_id.setup_github_identity("octo/other-keys")
    assert gh_id.settings_path().read_text(encoding="utf-8") == before_settings
    assert gh_id.cache_path().read_text(encoding="utf-8") == before_cache


def test_refresh_source_attribution_strict_mode_rejects_disallowed_provenance(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import pr_ops

    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    record = tracking.WorktreeRecord(
        worktree_id="wt-refresh-1",
        branch="worktree/wt-refresh-1",
        worktree_path=str(tmp_path),
        repo="demo",
        machine="host-a",
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title="Refresh strict test",
        status="active",
        completed_at=None,
        codename="custom-handle",
        codename_source="custom",
    )
    target_pr = tracking.PRRecord(
        repo="octo/demo", number=5, url="https://github.com/octo/demo/pull/5",
        state="open", provider="github", attribution_mode="codename", attribution_explicit=False,
    )
    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux", repo_name="demo",
        repos={"demo": cfg.RepoConfig(
            anchor=str(tmp_path), worktree_root=str(tmp_path),
            pr=cfg.PRConfig(enabled=True, provider="github", source_attribution="codename"),
        )},
    )
    err = pr_ops.refresh_source_attribution("wt-refresh-1", conf, record, target_pr, "a" * 40)
    assert "Encrypted PR attribution is required" in err


def test_setup_recovery_preserves_strict_policy_on_corrupt_settings(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    fake.files[gh_id.DEFAULT_KEY_PATH] = (gh_id.serialize_keyring("k1", {"k1": b"\x22" * 32}), "s1")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    gh_id.settings_path().write_text("{corrupt", encoding="utf-8")

    # Recovery without explicit flag preserves strict enforcement (fail closed)
    recovered = gh_id.setup_github_identity("octo/private-keys")
    assert recovered["require_encrypted"] is True

    # Explicit require_encrypted=False disables it
    relaxed = gh_id.setup_github_identity("octo/private-keys", require_encrypted=False)
    assert relaxed["require_encrypted"] is False


def test_preflight_pr_encryption_uses_frozen_policy_and_blocks_push_changes_before_push(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    record = tracking.WorktreeRecord(
        worktree_id="wt-frozen-1",
        branch="worktree/wt-frozen-1",
        worktree_path=str(tmp_path),
        repo="demo",
        machine="host-a",
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title="Frozen policy test",
        status="active",
        completed_at=None,
        codename="brisk-anvil",
        codename_source="built-in",
    )
    # Frozen anonymous PR is NOT blocked even when live config is codename + strict
    anon_pr = tracking.PRRecord(
        repo="octo/demo", number=1, url="https://github.com/octo/demo/pull/1",
        state="open", provider="github", attribution_mode="false", attribution_explicit=True,
    )
    assert identity_marker.preflight_pr_encryption(
        record, anon_pr, live_attribution="codename", source_attribution_configured=True,
    ) is None

    # Frozen codename PR IS blocked even when live config is false
    codename_pr = tracking.PRRecord(
        repo="octo/demo", number=2, url="https://github.com/octo/demo/pull/2",
        state="open", provider="github", attribution_mode="codename", attribution_explicit=True,
    )
    err = identity_marker.preflight_pr_encryption(
        record, codename_pr, live_attribution=False, source_attribution_configured=False,
    )
    assert err is not None and "Encrypted PR attribution is required" in err

    # Readable key + unavailable crypto backend MUST fail preflight before any push
    key_file = tmp_path / "k.key"
    key_file.write_text(base64.b64encode(b"\x55" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))
    monkeypatch.setattr(
        identity_marker, "_aesgcm",
        lambda k: (_ for _ in ()).throw(identity_marker.IdentityMarkerError("no crypto")),
    )
    err_crypto = identity_marker.preflight_pr_encryption(
        record, codename_pr, live_attribution="codename", source_attribution_configured=True,
    )
    assert err_crypto is not None and "encryption backend is unavailable" in err_crypto

    # Non-null invalid record must raise in strict mode rather than returning None
    bad_record = SimpleNamespace(worktree_id="", machine="", execution_machine="", sessions=[])
    with pytest.raises(identity_marker.IdentityMarkerError):
        root_chain._identity_field_for_marker(bad_record, SimpleNamespace(repo_name="demo", machine="h"))  # type: ignore[arg-type]


def test_preflight_create_rejects_numbered_missing_codename_and_respects_older_and_active_prs(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    key_file = tmp_path / "k.key"
    key_file.write_text(base64.b64encode(b"\x33" * 32).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv(identity_marker.KEY_ENV_VAR, str(key_file))

    no_codename_record = tracking.WorktreeRecord(
        worktree_id="wt-nocn-1",
        branch="worktree/wt-nocn-1",
        worktree_path=str(tmp_path),
        repo="demo",
        machine="host-a",
        platform="linux",
        started_at="2026-12-01T00:00:00",
        last_resumed_at="2026-12-01T00:00:00",
        resume_count=0,
        title="Missing codename test",
        status="active",
        completed_at=None,
        codename=None,
    )
    numbered_pr = tracking.PRRecord(
        repo="octo/demo", number=42, url="https://github.com/octo/demo/pull/42",
        branch="pr/existing", state="open", provider="github",
        attribution_mode="codename", attribution_explicit=True,
    )
    unopened_pr = tracking.PRRecord(
        repo="octo/demo", number=None, url="", branch="pr/unopened", state="creating",
        provider="github", attribution_mode="codename", attribution_explicit=True,
    )
    no_codename_record.prs = [numbered_pr, unopened_pr]

    # Already-numbered PR without a codename MUST fail preflight even with a usable key
    err = identity_marker.preflight_create_encryption(
        no_codename_record, new=False, branch="pr/existing",
        live_attribution="codename", source_attribution_configured=True,
        target_pr=numbered_pr,
    )
    assert err is not None and "no valid publishable codename" in err.lower()

    # Fresh/unopened PRs still allow missing codename so initial-open backfill can run
    assert identity_marker.preflight_create_encryption(
        no_codename_record, new=False, branch="pr/unopened",
        live_attribution="codename", source_attribution_configured=True,
        target_pr=unopened_pr,
    ) is None
    assert identity_marker.preflight_create_encryption(
        no_codename_record, new=True, branch=None,
        live_attribution="codename", source_attribution_configured=True,
        target_pr=None,
    ) is None

    # Explicitly selected older PR and `active`-state PRs use their frozen policy
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_marker, "load_identity_keys", lambda: ())
    older_anon = tracking.PRRecord(
        repo="octo/demo", number=10, url="https://github.com/octo/demo/pull/10",
        branch="pr/older-anon", state="active", provider="github",
        attribution_mode="false", attribution_explicit=True,
    )
    newer_codename = tracking.PRRecord(
        repo="octo/demo", number=11, url="https://github.com/octo/demo/pull/11",
        branch="pr/newer-cn", state="active", provider="github",
        attribution_mode="codename", attribution_explicit=True,
    )
    rec = tracking.WorktreeRecord(
        worktree_id="wt-multi-1", branch="worktree/wt-multi-1", worktree_path=str(tmp_path),
        repo="demo", machine="host-a", platform="linux",
        started_at="2026-12-01T00:00:00", last_resumed_at="2026-12-01T00:00:00",
        resume_count=0, title="Multi PR", status="active", completed_at=None,
        codename="brisk-anvil", codename_source="built-in",
        prs=[older_anon, newer_codename],
    )
    # Selecting the older anonymous active PR honors its frozen false mode (no key needed)
    assert identity_marker.preflight_create_encryption(
        rec, new=False, branch="pr/older-anon",
        live_attribution="codename", source_attribution_configured=True,
    ) is None
    # Active-state codename PR honors its frozen codename mode even when live config is false
    err_active = identity_marker.preflight_create_encryption(
        rec, new=False, branch="pr/newer-cn",
        live_attribution=False, source_attribution_configured=False,
    )
    assert err_active is not None and "Encrypted PR attribution is required" in err_active


def test_create_pr_preflights_after_reconciling_remotely_merged_anonymous_pr(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When a locally open anonymous PR merged remotely, reconciliation transitions
    create-pr onto a fresh codename-mode PR, so strict mode must block BEFORE push."""
    from agent_worktrees import config as cfg, git_ops, pr_ops

    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_marker, "load_identity_keys", lambda: ())

    wt_dir = tmp_path / "wt-reconcile-1"
    wt_dir.mkdir()
    tdir = tmp_path / "tracking"
    tdir.mkdir()

    anon_pr = tracking.PRRecord(
        repo="octo/demo", number=5, url="https://github.com/octo/demo/pull/5",
        branch="pr/old-anon", state="open", provider="github",
        attribution_mode="false", attribution_explicit=True,
    )
    rec = tracking.WorktreeRecord(
        worktree_id="wt-reconcile-1", branch="worktree/wt-reconcile-1", worktree_path=str(wt_dir),
        repo="demo", machine="host-a", platform="linux",
        started_at="2026-12-01T00:00:00", last_resumed_at="2026-12-01T00:00:00",
        resume_count=0, title="Replacement PR", status="active", completed_at=None,
        codename="brisk-anvil", codename_source="built-in",
        prs=[anon_pr],
    )
    tracking.save_record(rec, tdir / "wt-reconcile-1.yaml")

    pr_cfg = cfg.PRConfig(
        enabled=True, provider="github",
        source_attribution="codename", source_attribution_configured=True,
    )
    repo_cfg = cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path), default_branch="main", pr=pr_cfg)
    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux",
        repo_name="demo", repos={"demo": repo_cfg},
    )
    monkeypatch.setattr(cfg, "load_config", lambda: conf)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tdir)
    monkeypatch.setattr(git_ops, "is_clean", lambda **_k: (_ for _ in ()).throw(AssertionError("must not reach squash/push")))
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: False)

    def reconcile_marks_merged(record: tracking.WorktreeRecord | None, _c: Any) -> dict[str, Any]:
        assert record is not None
        record.prs[0].state = "merged"
        return {}

    monkeypatch.setattr(pr_ops, "_reconcile_active_pr", reconcile_marks_merged)
    res = pr_ops.create_pr("wt-reconcile-1", conf, title="Replacement PR")
    assert res["success"] is False
    assert "Encrypted PR attribution is required" in str(res.get("error", ""))


def test_create_pr_new_on_checked_out_live_feature_branch_preflights_reused_candidate(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """`create-pr --new --branch <live-feature>` when HEAD is already on `<live-feature>`
    dispatches to `_push_existing_feature()` which reuses the live PR's frozen policy;
    strict mode must preflight that reused candidate BEFORE pushing."""
    from agent_worktrees import config as cfg, git_ops, pr_creation_state, pr_ops, pr_publish

    monkeypatch.setenv(gh_id.REQUIRE_ENCRYPTED_ENV, "1")
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(identity_marker, "load_identity_keys", lambda: ())

    wt_dir = tmp_path / "wt-reuse-new-1"
    wt_dir.mkdir()
    tdir = tmp_path / "tracking"
    tdir.mkdir()

    live_codename_pr = tracking.PRRecord(
        repo="octo/demo", number=9, url="https://github.com/octo/demo/pull/9",
        branch="pr/live-feature", state="open", provider="github",
        attribution_mode="codename", attribution_explicit=True,
    )
    rec = tracking.WorktreeRecord(
        worktree_id="wt-reuse-new-1", branch="worktree/wt-reuse-new-1", worktree_path=str(wt_dir),
        repo="demo", machine="host-a", platform="linux",
        started_at="2026-12-01T00:00:00", last_resumed_at="2026-12-01T00:00:00",
        resume_count=0, title="Reuse on new", status="active", completed_at=None,
        codename="brisk-anvil", codename_source="built-in",
        prs=[live_codename_pr],
    )
    tracking.save_record(rec, tdir / "wt-reuse-new-1.yaml")

    # Live attribution is disabled, but the reused candidate has frozen codename mode
    pr_cfg = cfg.PRConfig(
        enabled=True, provider="github",
        source_attribution=False, source_attribution_configured=False,
    )
    repo_cfg = cfg.RepoConfig(anchor=str(tmp_path), worktree_root=str(tmp_path), default_branch="main", pr=pr_cfg)
    conf = cfg.Config(
        srcroot=str(tmp_path), machine="host-a", platform="linux",
        repo_name="demo", repos={"demo": repo_cfg},
    )
    monkeypatch.setattr(cfg, "load_config", lambda: conf)
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tdir)
    monkeypatch.setattr(pr_ops, "_reconcile_active_pr", lambda *_a, **_k: {})
    monkeypatch.setattr(git_ops, "is_clean", lambda **_k: True)
    monkeypatch.setattr(git_ops, "has_remote", lambda *_a, **_k: False)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *_a, **_k: "octo/demo")
    monkeypatch.setattr(git_ops, "_get_current_branch_safe", lambda *_a, **_k: "pr/live-feature")
    monkeypatch.setattr(pr_publish, "update_remote", lambda *a, **k: ("origin", "", "", ""))
    monkeypatch.setattr(pr_creation_state, "publication_source", lambda *a, **k: "")
    monkeypatch.setattr(
        pr_ops, "_push_existing_feature",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not push before preflight")),
    )

    res = pr_ops.create_pr("wt-reuse-new-1", conf, title="Reuse on new", new=True, branch="pr/live-feature")
    assert res["success"] is False
    assert "Encrypted PR attribution is required" in str(res.get("error", ""))


def test_verify_windows_private_sddl_enforces_owner_and_system_only() -> None:
    sid = "S-1-5-21-100-200-300-1001"
    alias_map = {"SY": "S-1-5-18", "LA": "S-1-5-21-100-200-300-500"}

    def resolver(value: str) -> str:
        return alias_map.get(value, value)
    for valid in (
        f"O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;SY)",
        f"O:{sid}D:P(A;;FA;;;SY)(A;;FA;;;{sid})",
        f"O:{sid}D:PAI(A;;FA;;;{sid})(A;;FA;;;SY)",
        f"O:{sid}D:P(A;;FA;;;OW)(A;;FA;;;SY)",
        f"O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;S-1-5-18)",
    ):
        gh_id._verify_windows_private_sddl(valid, sid, resolve_sid=resolver)

    # SDDL alias spelling (e.g. O:LA for built-in Administrator) resolves to numeric SID.
    gh_id._verify_windows_private_sddl(
        "O:LAD:P(A;;FA;;;LA)(A;;FA;;;SY)",
        "S-1-5-21-100-200-300-500",
        resolve_sid=resolver,
    )

    for invalid in (
        f"O:S-1-5-21-9-9-9-500D:P(A;;FA;;;{sid})(A;;FA;;;SY)",
        f"O:{sid}D:(A;;FA;;;{sid})(A;;FA;;;SY)",
        f"O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FR;;;BU)",
        f"O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;WD)",
        "D:P(A;;FA;;;SY)",
    ):
        with pytest.raises(ValueError):
            gh_id._verify_windows_private_sddl(invalid, sid, resolve_sid=resolver)


def test_protect_windows_private_file_s4u_two_step_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    target = tmp_path / "cache.json"
    target.write_text("{}", encoding="utf-8")
    calls: list[int] = []
    fail_on: set[int] = set()
    last_err = [0]

    class _FakeFn:
        def __init__(self, impl: Any) -> None:
            self._impl = impl
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, *args: Any) -> Any:
            return self._impl(*args)

    class _FakeAdvapi:
        def __init__(self) -> None:
            def _convert(_sddl: Any, _rev: Any, desc_ptr: Any, _size: Any) -> int:
                desc_ptr._obj.value = 1234
                return 1

            def _set_sec(_path: Any, info: int, _desc: Any) -> int:
                calls.append(info)
                if len(calls) == 1:
                    last_err[0] = 5
                    return 0
                if info in fail_on:
                    last_err[0] = 5
                    return 0
                return 1

            self.ConvertStringSecurityDescriptorToSecurityDescriptorW = _FakeFn(_convert)
            self.SetFileSecurityW = _FakeFn(_set_sec)

    class _FakeKernel:
        def __init__(self) -> None:
            self.LocalFree = _FakeFn(lambda _p: 0)

    def _fake_windll(name: str, **_kwargs: Any) -> Any:
        return _FakeAdvapi() if name == "advapi32" else _FakeKernel()

    monkeypatch.setattr(gh_id, "_is_windows_reparse_or_link", lambda _p: False)
    monkeypatch.setattr(gh_id, "_windows_token_user_sid", lambda: "S-1-5-21-1-2-3-1001")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_err[0], raising=False)

    gh_id._protect_windows_private_file(target)
    dacl_only = gh_id._DACL_SECURITY_INFORMATION | gh_id._PROTECTED_DACL_SECURITY_INFORMATION
    assert calls == [
        gh_id._OWNER_SECURITY_INFORMATION | dacl_only,
        dacl_only,
        gh_id._OWNER_SECURITY_INFORMATION,
    ]

    for failing_step in (dacl_only, gh_id._OWNER_SECURITY_INFORMATION):
        calls.clear()
        fail_on.clear()
        fail_on.add(failing_step)
        with pytest.raises(gh_id.IdentityGitHubError):
            gh_id._protect_windows_private_file(target)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS ACL protection test")
def test_windows_cache_uses_owner_acl_without_dpapi_and_reads_legacy_dpapi(
    isolated_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)
    # Simulate an OpenSSH/S4U session where user-scope DPAPI is unavailable.
    monkeypatch.setattr(
        gh_id, "_dpapi_unprotect",
        lambda _data: (_ for _ in ()).throw(gh_id.IdentityGitHubError("DPAPI unavailable in S4U")),
    )
    created = gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    doc = json.loads(gh_id.cache_path().read_text(encoding="utf-8"))
    assert doc["protected"] == "windows-acl"
    loaded = gh_id.load_cached_github_keyring()
    assert loaded is not None
    active_kid, keys = loaded
    assert active_kid == created["active_kid"]
    assert len(keys[active_kid]) == gh_id.KEY_BYTES

    # Permissive / failed ACL verification fails closed.
    with monkeypatch.context() as patch:
        patch.setattr(
            gh_id, "_verify_windows_private_file",
            lambda _path: (_ for _ in ()).throw(ValueError("overly broad ACL")),
        )
        assert gh_id.load_cached_github_keyring() is None

    # Legacy DPAPI-protected cache entries remain readable when DPAPI is available.
    legacy_key = b"\x77" * gh_id.KEY_BYTES
    doc["protected"] = "dpapi"
    doc["keys"] = {active_kid: base64.b64encode(b"fake-dpapi-blob").decode("ascii")}
    gh_id.cache_path().write_text(json.dumps(doc), encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(gh_id, "_dpapi_unprotect", lambda blob: legacy_key if blob == b"fake-dpapi-blob" else b"")
        legacy = gh_id.load_cached_github_keyring()
        assert legacy == (active_kid, {active_kid: legacy_key})


@pytest.mark.skipif(os.name != "nt", reason="Windows permissive parent directory ACL test")
def test_windows_cache_born_private_under_permissive_parent_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from ctypes import wintypes as w

    permissive_dir = tmp_path / "permissive-install"
    permissive_dir.mkdir()
    sid = gh_id._windows_token_user_sid()
    advapi: Any = getattr(ctypes, "WinDLL")("advapi32", use_last_error=True)
    kernel: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD)]
    convert.restype = w.BOOL
    apply_sec = advapi.SetFileSecurityW
    apply_sec.argtypes = [w.LPCWSTR, w.DWORD, w.LPVOID]
    apply_sec.restype = w.BOOL
    kernel.LocalFree.argtypes = [w.LPVOID]
    descriptor = w.LPVOID()
    # Grant BUILTIN\Users inheritable read on parent dir to verify cache is born protected.
    sddl = f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FR;;;BU)"
    assert convert(sddl, 1, ctypes.byref(descriptor), None)
    try:
        assert apply_sec(
            str(permissive_dir),
            gh_id._DACL_SECURITY_INFORMATION | gh_id._PROTECTED_DACL_SECURITY_INFORMATION,
            descriptor,
        )
    finally:
        kernel.LocalFree(descriptor)

    monkeypatch.setattr(cfg, "install_dir", lambda: permissive_dir)
    monkeypatch.delenv(identity_marker.KEY_ENV_VAR, raising=False)
    monkeypatch.setattr(gh_id, "_github_env", lambda repo, host: {})
    fake = _FakeGitHubServer(private=True, full_name="octo/private-keys")
    monkeypatch.setattr(gh_id, "_gh_api_json", fake)

    created = gh_id.setup_github_identity(
        "octo/private-keys", initialize=True, confirm_first_owner=True,
    )
    gh_id._verify_windows_private_file(gh_id.cache_path())
    loaded = gh_id.load_cached_github_keyring()
    assert loaded is not None and loaded[0] == created["active_kid"]
