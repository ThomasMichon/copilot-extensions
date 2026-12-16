"""Tests for the codespace relay shim: per-codespace token + scope broker (#44)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import socket
import stat
import os
import base64
import gzip
import json
import subprocess
import sys
import threading
import re
import shutil
import time

import pytest

from agent_codespaces import relay_token
from agent_codespaces.codespace_assets import asset_text, build_provision_command
from credential_relay.server import ScopeDenied


@pytest.fixture
def isolated_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(relay_token, "_TOKENS_FILE", tmp_path / "relay-tokens.json")
    return tmp_path


class TestRelayToken:
    @pytest.mark.parametrize("content", ["not-json", "[]", "null", '""'])
    def test_malformed_store_is_not_replaced(self, isolated_tokens, content):
        path = relay_token._TOKENS_FILE
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            relay_token.token_for("cs-new")
        assert path.read_text(encoding="utf-8") == content
        assert relay_token.validate("unknown") is False
        assert relay_token.authorize_azure(
            "unknown", "get-azure-token", {"resource": "https://example.com"},
        ) is False

    @pytest.mark.parametrize("operation", ["mint", "revoke"])
    def test_unreadable_store_is_not_replaced(self, isolated_tokens, monkeypatch, operation):
        path = relay_token._TOKENS_FILE
        relay_token.token_for("cs-existing")
        original = path.read_bytes()
        read_text = type(path).read_text

        def unavailable(self, *args, **kwargs):
            if self == path:
                raise PermissionError("synthetic persistent access failure")
            return read_text(self, *args, **kwargs)

        monkeypatch.setattr(type(path), "read_text", unavailable)
        with pytest.raises(OSError):
            if operation == "mint":
                relay_token.token_for("cs-new")
            else:
                relay_token.revoke("cs-existing")
        assert path.read_bytes() == original
        assert relay_token.validate("unknown") is False

    def test_transient_windows_replace_is_retried(self, isolated_tokens, monkeypatch):
        path = relay_token._TOKENS_FILE
        original_token = relay_token.token_for("cs-existing")
        replace = os.replace
        failures = []

        def sharing_violation(source, target):
            if os.fspath(target) == os.fspath(path) and not failures:
                error = PermissionError("synthetic sharing violation")
                error.winerror = 32
                failures.append(True)
                raise error
            return replace(source, target)

        monkeypatch.setattr(os, "replace", sharing_violation)
        new_token = relay_token.token_for("cs-new")
        assert failures == [True]
        assert relay_token.validate(new_token)
        assert relay_token.token_for("cs-existing") == original_token
        assert not list(path.parent.glob("*.tmp"))
        assert not list(path.parent.glob(".*.tmp"))

    def test_mint_is_stable_per_codespace(self, isolated_tokens):
        a = relay_token.token_for("cs-1")
        b = relay_token.token_for("cs-1")
        assert a == b and len(a) >= 32  # reused, not re-minted

    def test_distinct_codespaces_distinct_tokens(self, isolated_tokens):
        assert relay_token.token_for("cs-1") != relay_token.token_for("cs-2")

    def test_validate_accepts_minted_rejects_others(self, isolated_tokens):
        tok = relay_token.token_for("cs-1")
        assert relay_token.validate(tok) is True
        assert relay_token.validate("nope") is False
        assert relay_token.validate("") is False

    def test_revoke_invalidates(self, isolated_tokens):
        tok = relay_token.token_for("cs-1")
        relay_token.revoke("cs-1")
        assert relay_token.validate(tok) is False

    def test_connect_path_token_authorizes_the_default_azure_scope(self, isolated_tokens):
        """The ssh/copilot connect paths mint through ``scoped_relay_token``: an
        unscoped mint recorded ``allowed_resources: []`` and the relay denied
        every get-azure-token, so a CodeSpace's cloud-cache login fell through
        to an interactive browser flow that hangs unattended."""
        from agent_codespaces import config as cfg
        from agent_codespaces.relay_launch import scoped_relay_token

        stale = relay_token.token_for("cs-1")  # the old unscoped mint
        storage = {"scope": "https://storage.azure.com/.default"}
        with pytest.raises(ScopeDenied):
            relay_token.authorize_azure(stale, "get-azure-token", storage)
        tok = scoped_relay_token("cs-1", cfg.CodespacesConfig())
        assert tok == stale  # same secret, re-scoped in place
        assert relay_token.authorize_azure(tok, "get-azure-token", storage) is True
        with pytest.raises(ScopeDenied):
            relay_token.authorize_azure(
                tok, "get-azure-token",
                {"scope": "https://graph.microsoft.com/.default"},
            )


class TestRegisterRelay:
    def test_enables_ado_rest_azure_gated_by_codespace_token(self, isolated_tokens):
        from agent_codespaces.relay_provider import (
            DEFAULT_AZURE_RESOURCES,
            register_relay,
        )
        from credential_relay import RelayBuilder

        b = RelayBuilder()
        register_relay(b)
        srv = b.build()

        # With a request-scoped authorizer the az-login source is built
        # wide-open; per-token scope is enforced by the authorizer instead of a
        # static source allowlist, so the source itself allows any scope.
        az = [s for s in srv.sources if s.name == "az-login"]
        assert len(az) == 1
        assert az[0]._is_allowed("https://graph.microsoft.com/.default") is True

        # get-azure-token is gated by the request-scoped authorizer, and a token
        # minted with the default ADO REST + Storage scope authorizes exactly
        # those resources -- not an arbitrary one, and not an unknown token.
        assert "get-azure-token" in srv.token_required_actions
        assert srv.token_authorizer is not None
        ado = "499b84ac-1321-427f-aa17-267ca6975798"
        tok = relay_token.token_for(
            "cs-x", allowed_resources=list(DEFAULT_AZURE_RESOURCES)
        )
        assert srv.token_authorizer(tok, "get-azure-token", {"scope": ado}) is True
        assert srv.token_authorizer(
            tok, "get-azure-token",
            {"scope": "https://storage.azure.com/.default"},
        ) is True
        with pytest.raises(ScopeDenied):
            srv.token_authorizer(
                tok, "get-azure-token",
                {"scope": "https://graph.microsoft.com/.default"},
            )
        assert srv.token_authorizer(
            "wrong", "get-azure-token", {"scope": ado},
        ) is False

    def test_coexists_with_container_token_validator(self, isolated_tokens):
        """Both providers gate get-azure-token; either provider's token works."""
        from agent_codespaces.relay_provider import (
            DEFAULT_AZURE_RESOURCES,
            register_relay,
        )
        from credential_relay import RelayBuilder

        b = RelayBuilder()
        # Simulate the containers provider gating with its own boolean validator.
        b.require_token(["get-azure-token"], lambda t: t == "container-secret")
        register_relay(b)
        srv = b.build()

        assert srv.token_authorizer is not None
        ado = "499b84ac-1321-427f-aa17-267ca6975798"
        # Container token: authorized via the validator fallback + static scope.
        assert srv.token_authorizer(
            "container-secret", "get-azure-token", {"scope": ado},
        ) is True
        # Codespace token minted with the default scope: authorized via the
        # request-scoped authorizer.
        cs = relay_token.token_for(
            "cs-y", allowed_resources=list(DEFAULT_AZURE_RESOURCES)
        )
        assert srv.token_authorizer(cs, "get-azure-token", {"scope": ado}) is True
        assert srv.token_authorizer(
            "neither", "get-azure-token", {"scope": ado},
        ) is False

    def test_sets_ado_host_from_config(self, isolated_tokens, monkeypatch):
        """A configured ado_host is plumbed to the relay so host-less
        ``get-access-token`` requests resolve a default org (#64)."""
        from agent_codespaces import config as cfg
        from agent_codespaces.relay_provider import register_relay
        from credential_relay import RelayBuilder

        merged = cfg.CodespacesConfig()
        merged.credentials.ado_host = "example.visualstudio.com"
        monkeypatch.setattr(cfg, "load_merged_config", lambda *a, **k: merged)

        b = RelayBuilder()
        register_relay(b)
        srv = b.build()

        assert srv.ado_host == "example.visualstudio.com"

    def test_additional_azure_resources_are_config_opt_in(
        self, isolated_tokens, monkeypatch
    ):
        """Config may add exact Azure resources; defaults stay allowed."""
        from agent_codespaces import config as cfg
        from agent_codespaces.relay_provider import register_relay
        from credential_relay import RelayBuilder

        merged = cfg.CodespacesConfig()
        merged.credentials.sources["az-login"] = cfg.CredentialSourceConfig(
            enabled=True,
            allowed_resources=["https://graph.microsoft.com/"],
        )
        monkeypatch.setattr(cfg, "load_merged_config", lambda *a, **k: merged)

        b = RelayBuilder()
        register_relay(b)
        srv = b.build()
        az = [s for s in srv.sources if s.name == "az-login"][0]

        assert az._is_allowed("499b84ac-1321-427f-aa17-267ca6975798") is True
        assert az._is_allowed("https://storage.azure.com/.default") is True
        assert az._is_allowed("https://graph.microsoft.com/.default") is True

    def test_injected_token_source_wired_before_az_login(self, isolated_tokens):
        """The build wires the injected-token shim AHEAD of az-login so, when its
        env var is set, a host-minted bearer is served instead of shelling az;
        inert (passthrough) otherwise. It must precede az-login in routing."""
        from agent_codespaces.relay_provider import register_relay
        from credential_relay import RelayBuilder

        b = RelayBuilder()
        register_relay(b)
        srv = b.build()

        names = [s.name for s in srv.sources]
        assert "injected-azure-token" in names
        assert "az-login" in names
        assert names.index("injected-azure-token") < names.index("az-login")

    def test_no_ado_host_when_unconfigured(self, isolated_tokens, monkeypatch):
        """Unset ado_host leaves the relay default (None) -- never hardcoded."""
        from agent_codespaces import config as cfg
        from agent_codespaces.relay_provider import register_relay
        from credential_relay import RelayBuilder

        merged = cfg.CodespacesConfig()  # ado_host defaults to None
        monkeypatch.setattr(cfg, "load_merged_config", lambda *a, **k: merged)
        monkeypatch.delenv("CODESPACES_ADO_HOST", raising=False)

        b = RelayBuilder()
        register_relay(b)
        srv = b.build()

        assert srv.ado_host is None


class TestProvisioningAndClient:
    def test_provision_symlinks_helpers_onto_path(self):
        cmd = build_provision_command()
        # Bare-name helpers symlinked into ~/.local/bin (on PATH).
        assert 'ln -sf "$HOME/$_n" "$HOME/.local/bin/$_n"' in cmd

    def test_provision_hardens_headless_boot_git(self):
        """#18: provision persists GIT_TERMINAL_PROMPT=0 for login shells and
        invalidates the stale userEnvProbe cache, best-effort (never fails the
        whole provision)."""
        cmd = build_provision_command()
        assert "/etc/profile.d/10-codespaces-noninteractive-git.sh" in cmd
        assert "sudo tee" in cmd
        assert "env-loginInteractiveShell.json" in cmd
        # The hardening is wrapped so a sudo failure cannot abort provisioning.
        assert ") || true" in cmd
        # GIT_TERMINAL_PROMPT=0 rides in one of the base64 payloads.
        assert any(
            "GIT_TERMINAL_PROMPT=0" in payload
            for payload in _decoded_chunked_payloads(cmd)
        )

    def test_provision_scrubs_stale_azure_artifacts_npm_tokens(self):
        """A baked ~/.npmrc token for an Azure Artifacts feed is removed so npm
        flows re-borrow instead of trusting a stale file after resume (#184)."""
        cmd = build_provision_command()
        decoded = "\n".join(_decoded_chunked_payloads(cmd))

        assert ".npmrc" in decoded
        assert "_authtoken" in decoded
        assert "pkgs.dev.azure.com" in decoded
        assert ".visualstudio.com" in decoded

    def test_relay_client_has_scoped_azure_branch(self):
        client = asset_text("ado-auth-helper-relay")
        assert 'SCOPE="${1:-}"' in client
        assert 'RELAY_TOKEN="${LC_GIT_CREDENTIAL_RELAY_TOKEN:-}"' in client
        # Scoped get-access-token routes to the gated get-azure-token action.
        assert "get-azure-token" in client
        assert "scope=" in client
        assert "auth=" in client

    def test_relay_client_parses_resource_flag_for_get_access_token(self):
        """`get-access-token --resource <guid>` (the downstream npm-token helper's exact
        invocation) must resolve SCOPE to the guid, not the literal
        ``--resource`` string (#384): a bare positional mis-parse silently
        denied the allowlist lookup and returned empty output."""
        def _is_shell_launcher_stub(path):
            p = (path or "").lower()
            return "windowsapps" in p or "system32" in p

        bash = next(
            (
                b for b in _bash_candidates()
                if _bash_runs(b) and not _is_wsl_bash(b)
                and not _is_shell_launcher_stub(b)
            ),
            None,
        )
        if not bash:
            pytest.skip("no non-WSL bash found for shell-script parsing test")
        prologue = asset_text("ado-auth-helper-relay").split(
            'DEFAULT_RELAY_PORT=9857', 1
        )[0]
        script = prologue + '\necho "ACTION=$ACTION SCOPE=$SCOPE"\n'
        for args, expected_scope in (
            (["get-access-token", "--resource", "499b84ac-guid"], "499b84ac-guid"),
            (["get-access-token", "--scope", "https://x/.default"], "https://x/.default"),
            (["get-access-token", "--resource=499b84ac-guid"], "499b84ac-guid"),
            (["get-access-token", "bare-scope"], "bare-scope"),
            (["get-access-token"], ""),
        ):
            result = subprocess.run(
                [bash, "-c", script, "ado-auth-helper-relay", *args],
                capture_output=True, text=True, timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert f"SCOPE={expected_scope}" in result.stdout, result.stdout

    def test_relay_client_fails_loudly_on_denied_azure_token(self):
        """A denied/empty get-azure-token response prints a diagnostic instead
        of silently exiting 1 (#384 direction 3)."""
        client = asset_text("ado-auth-helper-relay")
        assert "get-azure-token denied for scope=" in client
        assert "no ADO access token available for host=" in client
        assert "no credential relay reachable and no cached" in client

    def test_relay_client_states_confirmed_denial_when_relay_replies_explicitly(
        self, tmp_path,
    ):
        """#4367: when the relay's response carries an explicit
        ``error=access_denied`` line (rather than closing with zero bytes),
        the client states the denial with certainty instead of the older
        "likely" heuristic."""
        with _OneShotRelay("error=access_denied\nreason=resource_not_allowed\n\n") as relay:
            result = _run_bare_token(
                relay.port, "azure", "https://denied.example.com/.default",
                tmp_path / "cache",
            )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "confirmed this resource is not in the host's Azure allowlist" in (
            result.stderr
        )
        assert relay.request.decode("utf-8") == (
            "get-azure-token\nscope=https://denied.example.com/.default\n\n"
        )

    def test_relay_client_still_diagnoses_denial_against_an_older_relay(
        self, tmp_path,
    ):
        """A relay predating the explicit ``error=`` response line (a bare
        empty reply) still gets the pre-#4367 "likely" diagnostic -- the new
        client-side logic must not regress compatibility with an
        unpatched/older relay."""
        with _OneShotRelay("\n\n") as relay:
            result = _run_bare_token(
                relay.port, "azure", "https://denied.example.com/.default",
                tmp_path / "cache",
            )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "resource likely not in the host's Azure allowlist" in result.stderr

    def test_relay_client_skips_stale_cache_on_explicit_denial(self, tmp_path):
        """#4367: an explicit policy denial must never fall through to a
        stale cached token from before this scope's allowlist entry was
        revoked -- the relay just said, in-band, that it's no longer
        authorized."""
        cache_dir = tmp_path / "cache"
        keymat = "https://revoked.example.com/.default"
        with _OneShotRelay("protocol=https\nhost=x\ntoken=STALE-TOKEN\n\n") as relay:
            first = _run_bare_token(relay.port, "azure", keymat, cache_dir)
        assert first.returncode == 0
        assert first.stdout.strip() == "STALE-TOKEN"

        with _OneShotRelay(
            "error=access_denied\nreason=resource_not_allowed\n\n"
        ) as relay:
            second = _run_bare_token(relay.port, "azure", keymat, cache_dir)

        assert second.returncode == 1
        assert second.stdout == ""
        assert "STALE-TOKEN" not in second.stdout

    def test_relay_client_does_not_impersonate_azure_helper(self):
        client = asset_text("ado-auth-helper-relay")
        assert "LC_GIT_CREDENTIAL_RELAY_HELPER" not in client
        assert "azure-auth-helper" not in client

    def test_relay_client_discovers_ado_host_for_bare_token(self):
        """The host-less get-access-token path supplies an ADO host so the
        relay can resolve which org to mint a token for (#64)."""
        client = asset_text("ado-auth-helper-relay")
        # Explicit env override, then git-remote discovery (never hardcoded).
        assert 'ADO_HOST="${LC_GIT_CREDENTIAL_RELAY_ADO_HOST:-}"' in client
        assert "remote -v" in client
        assert "visualstudio" in client and "azure.com" in client
        # The discovered host becomes the request's host field and is passed to
        # python as the direct-mode key material.
        assert '"host=" + keymat' in client
        assert '_KEYMAT="$ADO_HOST"' in client

    def test_relay_client_caches_bare_tokens_for_offline_fallback(self):
        """A recently-served bare token is cached (0600) and served as a fallback
        when the relay is briefly unreachable, so an in-flight rush/npm/nuget
        fetch survives a relay-host sleep / tunnel drop (#145/#617)."""
        client = asset_text("ado-auth-helper-relay")
        # Cache location + conservative env-overridable TTL, 0600 files.
        assert 'RELAY_TOKEN_CACHE_DIR="$HOME/.agent-bridge/token-cache"' in client
        assert (
            'RELAY_TOKEN_CACHE_TTL="${LC_GIT_CREDENTIAL_RELAY_CACHE_TTL:-1500}"'
            in client
        )
        assert "os.umask(0o177)" in client
        # A live relay is preferred and refreshes the cache; the cache is only a
        # fallback, and an expired entry is never served.
        assert "_write_cache(tok)" in client
        assert "_read_cache()" in client
        assert "expired" in client
        # Both the scoped (azure) and direct (access) bare-token modes are cached.
        assert '_MODE="azure"' in client and '_MODE="access"' in client

    def test_relay_client_offline_bare_token_falls_through_to_cache(self):
        """With no live relay, a bare-token request falls through (empty port) so
        the on-device cache fallback can run."""
        client = asset_text("ado-auth-helper-relay")
        assert 'elif [ "$ACTION" = "get-access-token" ] || [ "$ACTION" = "get" ]' in client
        # The python treats an empty/invalid port as "no relay" -> cache only.
        assert "if not port:" in client

    def test_relay_client_caches_git_credentials_for_offline_fallback(self):
        """Git credential `get` uses the same short-TTL fallback cache."""
        client = asset_text("ado-auth-helper-relay")
        assert 'elif [ "$ACTION" = "get-access-token" ] || [ "$ACTION" = "get" ]' in client
        assert "python3 -c '" in client
        assert 'python3 - "$RELAY_PORT" "$RELAY_TOKEN_CACHE_DIR"' not in client
        assert 'keymat = "%s|%s|%s"' in client
        assert '".gitcred"' in client
        assert "served git credential from short-TTL cache" in client
        assert "os.umask(0o177)" in client

    def test_wrapper_routes_dead_relay_cache_backed_actions_to_cache(self):
        """A relay-launched headless helper call still reaches the relay client
        after the live port drops for both git creds and bare tokens."""
        wrapper = asset_text("ado-auth-helper-wrapper")
        assert "isCacheBackedAction" in wrapper
        assert 'action === "get" || action === "get-access-token"' in wrapper
        assert "env && isCacheBackedAction() && isExecutable(RELAY_CLIENT)" in wrapper
        assert "return { port: \"\", token: \"\", adoHost: \"\" }" in wrapper
        assert "Plain VS Code shells with no relay env keep" in wrapper
        assert "LC_GIT_CREDENTIAL_RELAY" in wrapper
        assert "short-TTL on-CodeSpace cache" in wrapper

    def test_relay_client_discovers_live_port_from_mappings(self):
        """The relay client resolves a *live* relay via the port-mapping files
        the launch prelude publishes -- so a dispatched tool shell that never
        inherited LC_GIT_CREDENTIAL_RELAY (or inherited a dead port) still finds
        an active channel back to the caller (dotfiles #489/#187/#19)."""
        client = asset_text("ado-auth-helper-relay")
        assert 'RELAY_PORTS_DIR="$HOME/.agent-bridge/relay-ports"' in client
        assert "_relay_connects()" in client
        assert "ping\\n\\n" in client
        assert "pong" in client
        # The inherited env port is checked only for TCP reachability; ping is
        # not allowed to gate the real fetch (old relays do not answer ping).
        assert '! _relay_connects "$RELAY_PORT"' in client
        # Discovery enumerates mappings, prefers pong, and prunes only a dead channel.
        assert "glob.glob" in client
        assert "os.unlink" in client
        # Legacy default-port probe remains as the final fallback.
        assert "DEFAULT_RELAY_PORT" in client

    def test_wrapper_discovers_live_port_from_mappings(self):
        """The Node wrapper mirrors the relay client's discovery so it picks the
        relay path (vs the VS Code helper) whenever a live channel exists."""
        wrapper = asset_text("ado-auth-helper-wrapper")
        assert "RELAY_PORTS_DIR" in wrapper
        assert "discoverFromMappings" in wrapper
        assert "probeRelay" in wrapper
        assert "ping\\\\n\\\\n" in wrapper
        assert "pong" in wrapper
        assert "resolveRelay" in wrapper
        assert "unlinkSync" in wrapper  # prune a dead channel's stale mapping
        # A discovered token/host is restored into the relay client's env.
        assert "LC_GIT_CREDENTIAL_RELAY_TOKEN" in wrapper
        assert "LC_GIT_CREDENTIAL_RELAY_GITHUB_ACCOUNT" in wrapper
        assert "LC_GIT_CREDENTIAL_RELAY_HELPER" not in wrapper

    def test_relay_client_plumbs_github_account_to_git_get(self):
        client = asset_text("ado-auth-helper-relay")
        assert "LC_GIT_CREDENTIAL_RELAY_GITHUB_ACCOUNT" in client
        assert "username=\" + github_account" in client
        assert 'm.get("github_account", "")' in client
        assert "IFS=$'\\x1f' read -r _dport _dtoken _dhost _dghaccount" in client
        assert "IFS=$'\\t' read -r _dport _dtoken _dhost _dghaccount" in client


def _git_cache_python() -> str:
    client = asset_text("ado-auth-helper-relay")
    marker = "python3 -c '\n"
    start = client.index(marker) + len(marker)
    end = client.index('\n\' "$RELAY_PORT" "$RELAY_TOKEN_CACHE_DIR"', start)
    return client[start:end]


def _bare_token_python() -> str:
    """Extract the ``get-access-token``/``get-azure-token`` embedded script
    (the second heredoc), for direct invocation in a live-relay test."""
    client = asset_text("ado-auth-helper-relay")
    marker = '"$RELAY_TOKEN_CACHE_DIR" "$RELAY_TOKEN_CACHE_TTL" <<\'PY\'\n'
    start = client.index(marker) + len(marker)
    end = client.index("\nPY\n", start)
    return client[start:end]


def _run_bare_token(port: int, mode: str, keymat: str, cache_dir, ttl: int = 1500):
    return subprocess.run(
        [sys.executable, "-c", _bare_token_python(),
         str(port), mode, keymat, "", str(cache_dir), str(ttl)],
        text=True, capture_output=True, timeout=10, check=False,
    )


def _forge_credential_python() -> str:
    client = asset_text("ado-auth-helper-relay")
    return client.split("<<'FORGE_PY'\n", 1)[1].split("\nFORGE_PY\n", 1)[0]


def _run_forge_credential(port, *options):
    return subprocess.run(
        [sys.executable, "-c", _forge_credential_python(), str(port), "synthetic-relay-auth",
         "--api-base", "https://dev.azure.com/example", "--repository", "Project/repository", *options],
        text=True, capture_output=True, timeout=15, check=False,
    )


def test_forge_credential_preserves_real_relay_expiry_and_gated_azure_action():
    expiry = int(time.time()) + 600
    with _OneShotRelay(f"token=synthetic-bearer\nexpires_on={expiry}\n\n") as relay:
        result = _run_forge_credential(relay.port)
    assert result.returncode == 0, result.stderr
    credential = json.loads(result.stdout)
    assert credential == {
        "schema": "fleet-manager.forge-credential", "version": 1,
        "token": "synthetic-bearer", "expires_at": expiry,
        "forge": {
            "provider": "azure-devops", "api_base": "https://dev.azure.com/example",
            "repository": "Project/repository", "permission": "observe", "authentication": "bearer",
        },
    }
    assert relay.request == (
        b"get-azure-token\nscope=499b84ac-1321-427f-aa17-267ca6975798\n"
        b"auth=synthetic-relay-auth\n\n"
    )
    assert not result.stderr


@pytest.mark.parametrize("response", [
    "token=synthetic-secret\n\n",
    "token=synthetic-secret\nexpires_on=1\n\n",
    "token=synthetic-secret\nexpires_on=nan\n\n",
    "token=synthetic-secret\nexpires_on=inf\n\n",
    "token=synthetic-secret\nexpires_on=invalid\n\n",
    "token=synthetic-secret\ntoken=other\nexpires_on=9999999999\n\n",
    "token=synthetic-secret\nexpires_on=9999999999\nerror=access_denied\n\n",
])
def test_forge_credential_never_invents_lifetime_or_falls_back_after_denial(response):
    with _OneShotRelay(response) as relay:
        result = _run_forge_credential(relay.port)
    assert result.returncode != 0 and not result.stdout
    assert "unavailable or denied" in result.stderr
    assert "synthetic-secret" not in result.stderr


@pytest.mark.parametrize("options", [
    ("--api-base", "http://dev.azure.com/example"),
    ("--api-base", "https://user:secret@dev.azure.com/example"),
    ("--api-base", "https://example.invalid"),
    ("--repository", "Project/repository\ninjected"),
])
def test_forge_credential_rejects_invalid_targets_before_connect(options):
    result = _run_forge_credential(0, *options)
    assert result.returncode != 0 and not result.stdout
    assert "secret" not in result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")
def test_typed_wrapper_refuses_instead_of_using_raw_vscode_fallback():
    wrapper = asset_text("ado-auth-helper-wrapper")
    start = wrapper.index('if (process.argv[2] === "get-forge-credential") {')
    end = wrapper.index("\n// Relay-first, then", start)
    program = """
process.argv = ["node", "helper", "get-forge-credential", "--api-base", "https://dev.azure.com/example"];
const RELAY_CLIENT = "fixture";
function isExecutable() { return true; }
function resolveRelay() { return null; }
function failQuietly(message) { console.error(message); process.exit(1); }
function useRelay() { throw new Error("unexpected relay"); }
""" + wrapper[start:end] + '\nconsole.log("raw helper fallback");'
    result = subprocess.run(
        ["node", "-e", program], text=True, capture_output=True, timeout=10, check=False,
    )
    assert result.returncode == 1 and not result.stdout
    assert "require the authorized relay" in result.stderr


def _decoded_chunked_payloads(cmd: str) -> list[str]:
    payloads = []
    block_re = re.compile(
        r'_f="\$HOME/[^"]+"; : > "\$_f";\n(?P<body>.*?)\nbase64 -d "\$_f"',
        re.S,
    )
    for block in block_re.finditer(cmd):
        chunks = re.findall(r"printf %s '([^']+)' >> \"\$_f\"", block.group("body"))
        payloads.append(
            gzip.decompress(base64.b64decode("".join(chunks))).decode("utf-8")
        )
    return payloads


class _OneShotRelay:
    def __init__(self, response: str) -> None:
        self.response = response.encode("utf-8")
        self.request = b""
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.port = 0

    def __enter__(self):
        self._thread.start()
        if not self._ready.wait(timeout=5):  # pragma: no cover
            raise RuntimeError("relay did not start")
        return self

    def __exit__(self, *_exc):
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            self.port = sock.getsockname()[1]
            self._ready.set()
            conn, _addr = sock.accept()
            with conn:
                while b"\n\n" not in self.request:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    self.request += chunk
                conn.sendall(self.response)


class _SilentRelay:
    def __init__(self) -> None:
        self.request = b""
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.port = 0

    def __enter__(self):
        self._thread.start()
        if not self._ready.wait(timeout=5):  # pragma: no cover
            raise RuntimeError("relay did not start")
        return self

    def __exit__(self, *_exc):
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            self.port = sock.getsockname()[1]
            self._ready.set()
            conn, _addr = sock.accept()
            with conn:
                try:
                    conn.settimeout(0.3)
                    self.request = conn.recv(4096)
                    while conn.recv(4096):
                        pass
                except OSError:
                    pass


def _run_git_cache(cache_dir, port: int, ttl: int, request: str, *, github_account: str = ""):
    env = {k: v for k, v in os.environ.items() if k != "LC_GIT_CREDENTIAL_RELAY_GITHUB_ACCOUNT"}
    if github_account:
        env["LC_GIT_CREDENTIAL_RELAY_GITHUB_ACCOUNT"] = github_account
    return subprocess.run(
        [sys.executable, "-c", _git_cache_python(), str(port), str(cache_dir), str(ttl)],
        input=request,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
        env=env,
    )


class _ScriptedRelay:
    """Answers successive connections with successive responses."""

    def __init__(self, *responses: str) -> None:
        self.responses = [r.encode("utf-8") for r in responses]
        self.requests: list[bytes] = []
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.port = 0

    def __enter__(self):
        self._thread.start()
        if not self._ready.wait(timeout=5):  # pragma: no cover
            raise RuntimeError("relay did not start")
        return self

    def __exit__(self, *_exc):
        self._thread.join(timeout=10)

    def _serve(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(2)
            self.port = sock.getsockname()[1]
            self._ready.set()
            for response in self.responses:
                conn, _addr = sock.accept()
                with conn:
                    request = b""
                    while b"\n\n" not in request:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        request += chunk
                    self.requests.append(request)
                    conn.sendall(response)


def _bash_candidates():
    """Candidate bash executables, in preference order: whatever is on PATH,
    then the well-known Git-Bash locations on Windows."""
    candidates = []
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    if os.name == "nt":
        candidates.extend([
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ])
    return candidates


def _bash_runs(bash) -> bool:
    """True iff ``bash`` exists and can run a trivial login shell. Tolerates a
    slow/cold WSL launch (TimeoutExpired) by treating it as unusable."""
    if not bash or not os.path.exists(bash):
        return False
    try:
        result = subprocess.run(
            [bash, "-lc", "echo ok"],
            text=True, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "ok" in result.stdout


def _require_bash():
    for bash in _bash_candidates():
        if _bash_runs(bash):
            return bash
    pytest.skip("bash is required for /dev/tcp relay-helper probes")


def _is_wsl_bash(bash) -> bool:
    """A WSL launcher runs the shell *inside* the WSL VM -- a genuinely
    different runtime from a host-native shell (MSYS2/Git Bash), even when
    its network namespace happens to reach the host (e.g. this machine's
    `.wslconfig` sets `networkingMode=mirrored`, which lets WSL's loopback
    reach the Windows host's -- so a bare loopback-reachability probe alone
    is NOT a reliable WSL exclusion here). Exclude both known WSL launcher
    locations: the Microsoft Store alias under ``WindowsApps``, and the
    classic ``C:\\Windows\\System32\\bash.exe`` launcher."""
    lowered = (bash or "").lower()
    return "windowsapps" in lowered or "\\system32\\bash.exe" in lowered


def _bash_reaches_host_loopback(bash) -> bool:
    """True iff ``bash``'s ``/dev/tcp`` can reach a socket bound on the *host*
    loopback (127.0.0.1). Git Bash (MSYS2) uses the host network stack and
    succeeds; used to confirm a non-WSL candidate before the probe tests run."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        script = (
            '{ exec 3<>"/dev/tcp/127.0.0.1/%d"; } 2>/dev/null && echo ok || echo no'
            % port
        )
        try:
            r = subprocess.run(
                [bash, "-c", script],
                text=True, capture_output=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return r.stdout.strip() == "ok"


def _require_host_loopback_bash():
    """A host-native bash whose ``/dev/tcp`` reaches the host loopback, so the
    relay-probe tests (which bind a fake relay on the Windows-host 127.0.0.1 and
    expect the wrapper's bash probe to connect to it) can run. Excludes the WSL
    launcher (isolated loopback) and prefers Git Bash; skips when none qualifies
    -- e.g. a Windows host whose only bash is WSL2, whose loopback is isolated."""
    for bash in _bash_candidates():
        if _is_wsl_bash(bash) or not _bash_runs(bash):
            continue
        if _bash_reaches_host_loopback(bash):
            return bash
    pytest.skip(
        "no host-loopback-capable bash found (WSL bash has an isolated loopback "
        "namespace); the host-relay /dev/tcp probe tests need a host-native bash"
    )


def _require_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for wrapper probe tests")
    return node


def _extract_bash_relay_connects() -> str:
    client = asset_text("ado-auth-helper-relay")
    start = client.index("_relay_connects() {")
    end = client.index("\n}\n\n# Port-discovery", start) + len("\n}")
    return client[start:end]


def _extract_discovery_python() -> str:
    client = asset_text("ado-auth-helper-relay")
    start = client.index("<<'PY'\n") + len("<<'PY'\n")
    end = client.index("\nPY\n)\"", start)
    return client[start:end]


def _extract_js_function(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.index(marker)
    brace = src.index("{", start)
    depth = 0
    for idx in range(brace, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[start:idx + 1]
    raise AssertionError(f"could not extract {name}")


def _write_mapping(
    path, port: int, token: str = "", ado_host: str = "", github_account: str = ""
) -> None:
    path.write_text(
        json.dumps({
            "port": port,
            "token": token,
            "ado_host": ado_host,
            "github_account": github_account,
        }),
        encoding="utf-8",
    )


@contextmanager
def _reserved_closed_port() -> Iterator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


class TestRelayServingLiveness:
    def test_bash_env_liveness_is_connect_not_ping_gated(self):
        bash = _require_host_loopback_bash()
        probe = _extract_bash_relay_connects() + '\n_relay_connects "$1"\n'
        env = {**os.environ, "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5"}

        with _OneShotRelay("pong\n\n") as relay:
            live = subprocess.run(
                [bash, "-c", probe, "bash", str(relay.port)],
                env=env,
                timeout=5,
                check=False,
            )
        assert live.returncode == 0

        with _SilentRelay() as relay:
            accepted = subprocess.run(
                [bash, "-c", probe, "bash", str(relay.port)],
                env=env,
                timeout=5,
                check=False,
            )
        assert accepted.returncode == 0

    def test_python_discovery_adopts_only_serving_and_prunes_silent(
        self, tmp_path
    ):
        code = _extract_discovery_python()
        ports_dir = tmp_path / "relay-ports"
        ports_dir.mkdir()
        env = {**os.environ, "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5"}

        with _reserved_closed_port() as closed, _OneShotRelay("pong\n\n") as serving, _OneShotRelay("not-pong\n\n") as old_relay:
            assert closed not in (serving.port, old_relay.port)
            serving_file = ports_dir / "serving.json"
            old_file = ports_dir / "old.json"
            closed_file = ports_dir / "closed.json"
            _write_mapping(serving_file, serving.port, token="tok", ado_host="host")
            _write_mapping(old_file, old_relay.port, token="bad")
            _write_mapping(closed_file, closed, token="closed")
            os.utime(serving_file, (100, 100))
            os.utime(old_file, (200, 200))  # newest is old/no-ping
            os.utime(closed_file, (300, 300))

            result = subprocess.run(
                [sys.executable, "-c", code, str(ports_dir)],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )

        assert result.returncode == 0
        assert result.stdout.rstrip("\r\n") == f"{serving.port}\x1ftok\x1fhost\x1f"
        assert serving_file.exists()
        assert old_file.exists()
        assert not closed_file.exists()

    def test_python_discovery_falls_back_to_connectable_without_pong(self, tmp_path):
        code = _extract_discovery_python()
        ports_dir = tmp_path / "relay-ports"
        ports_dir.mkdir()
        env = {**os.environ, "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5"}

        with _OneShotRelay("not-pong\n\n") as old_relay:
            mapping = ports_dir / "old.json"
            _write_mapping(mapping, old_relay.port, token="tok", ado_host="host")

            result = subprocess.run(
                [sys.executable, "-c", code, str(ports_dir)],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

        assert result.returncode == 0
        assert result.stdout.rstrip("\r\n") == f"{old_relay.port}\x1ftok\x1fhost\x1f"
        assert mapping.exists()

    def test_python_discovery_preserves_empty_ado_host_with_github_account(self, tmp_path):
        code = _extract_discovery_python()
        ports_dir = tmp_path / "relay-ports"
        ports_dir.mkdir()
        env = {**os.environ, "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5"}

        with _OneShotRelay("pong\n\n") as relay:
            _write_mapping(
                ports_dir / "mapping.json",
                relay.port,
                token="tok",
                ado_host="",
                github_account="alice",
            )
            result = subprocess.run(
                [sys.executable, "-c", code, str(ports_dir)],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )

        assert result.returncode == 0
        assert result.stdout.strip() == f"{relay.port}\x1ftok\x1f\x1falice"

    def test_python_discovery_preserves_both_and_neither_optional_fields(self, tmp_path):
        code = _extract_discovery_python()
        env = {**os.environ, "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5"}

        ports_dir = tmp_path / "both"
        ports_dir.mkdir()
        with _OneShotRelay("pong\n\n") as relay:
            _write_mapping(
                ports_dir / "mapping.json",
                relay.port,
                token="tok",
                ado_host="ado.example",
                github_account="alice",
            )
            both = subprocess.run(
                [sys.executable, "-c", code, str(ports_dir)],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
        assert both.stdout.rstrip("\r\n") == f"{relay.port}\x1ftok\x1fado.example\x1falice"

        ports_dir = tmp_path / "neither"
        ports_dir.mkdir()
        with _OneShotRelay("pong\n\n") as relay:
            _write_mapping(ports_dir / "mapping.json", relay.port, token="tok")
            neither = subprocess.run(
                [sys.executable, "-c", code, str(ports_dir)],
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
        assert neither.stdout.rstrip("\r\n") == f"{relay.port}\x1ftok\x1f\x1f"

    def test_wrapper_probe_distinguishes_pong_connect_dead(self, tmp_path):
        bash = _require_host_loopback_bash()
        node = _require_node()
        wrapper = asset_text("ado-auth-helper-wrapper")
        script = (
            'const cp = require("child_process");\n'
            + _extract_js_function(wrapper, "probeRelay")
            + '\nconsole.log(probeRelay(process.argv[2]));\n'
        )
        probe = tmp_path / "probe-is-live.js"
        probe.write_text(script, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": os.path.dirname(bash) + os.pathsep + os.environ.get("PATH", ""),
            "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5",
        }

        with _OneShotRelay("pong\n\n") as relay:
            live = subprocess.run(
                [node, str(probe), str(relay.port)],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
        assert live.stdout.strip() == "pong"

        with _reserved_closed_port() as closed:
            dead = subprocess.run(
                [node, str(probe), str(closed)],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
        assert dead.stdout.strip() == "dead"

    def test_wrapper_discovery_adopts_serving_and_prunes_dead(
        self, tmp_path
    ):
        bash = _require_host_loopback_bash()
        node = _require_node()
        wrapper = asset_text("ado-auth-helper-wrapper")
        ports_dir = tmp_path / "relay-ports"
        ports_dir.mkdir()
        script = (
            'const cp = require("child_process");\n'
            'const fs = require("fs");\n'
            'const path = require("path");\n'
            f'const RELAY_PORTS_DIR = {json.dumps(str(ports_dir))};\n'
            + _extract_js_function(wrapper, "probeRelay")
            + "\n"
            + _extract_js_function(wrapper, "discoverFromMappings")
            + "\nconst r = discoverFromMappings();\n"
            + "console.log(JSON.stringify(r));\n"
            + "process.exit(r ? 0 : 1);\n"
        )
        probe = tmp_path / "probe-discovery.js"
        probe.write_text(script, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": os.path.dirname(bash) + os.pathsep + os.environ.get("PATH", ""),
            "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5",
        }

        # Keep the non-listening endpoint reserved throughout discovery.
        with _reserved_closed_port() as closed, _OneShotRelay("pong\n\n") as serving:
            assert closed != serving.port
            serving_file = ports_dir / "serving.json"
            closed_file = ports_dir / "closed.json"
            _write_mapping(serving_file, serving.port, token="tok", ado_host="host")
            _write_mapping(closed_file, closed, token="closed")
            os.utime(serving_file, (100, 100))
            os.utime(closed_file, (300, 300))

            result = subprocess.run(
                [node, str(probe)],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

        assert result.returncode == 0
        assert json.loads(result.stdout) == {
            "port": str(serving.port),
            "token": "tok",
            "adoHost": "host",
        }
        assert serving_file.exists()
        assert not closed_file.exists()

    def test_wrapper_env_port_without_ping_routes_to_relay_client(self, tmp_path):
        """Version skew: a new wrapper must still use an env relay port when an
        older server accepts real requests but does not implement ping. The
        previous ping-gated resolveRelay returned an empty cache-only port here."""
        bash = _require_bash()
        node = _require_node()
        wrapper = asset_text("ado-auth-helper-wrapper")
        script = (
            'const cp = require("child_process");\n'
            'const fs = require("fs");\n'
            'const path = require("path");\n'
            'const DEFAULT_RELAY_PORT = 1;\n'
            'const RELAY_PORTS_DIR = "__absent__";\n'
            'const RELAY_CLIENT = "__relay_client__";\n'
            'function isExecutable(_p) { return true; }\n'
            + _extract_js_function(wrapper, "probeRelay")
            + "\n"
            + _extract_js_function(wrapper, "isLive")
            + "\n"
            + _extract_js_function(wrapper, "canConnect")
            + "\n"
            + _extract_js_function(wrapper, "isCacheBackedAction")
            + "\n"
            + _extract_js_function(wrapper, "discoverFromMappings")
            + "\n"
            + _extract_js_function(wrapper, "resolveRelay")
            + "\nconst r = resolveRelay();\n"
            + "console.log(JSON.stringify(r));\n"
        )
        probe = tmp_path / "probe-resolve-env.js"
        probe.write_text(script, encoding="utf-8")
        env = {
            **os.environ,
            "PATH": os.path.dirname(bash) + os.pathsep + os.environ.get("PATH", ""),
            "LC_GIT_CREDENTIAL_RELAY_PING_TIMEOUT": "0.5",
            "LC_GIT_CREDENTIAL_RELAY_TOKEN": "tok",
        }

        with _OneShotRelay("not-pong\n\n") as old_relay:
            env["LC_GIT_CREDENTIAL_RELAY"] = str(old_relay.port)
            result = subprocess.run(
                [node, str(probe), "get"],
                env=env,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )

        assert result.returncode == 0
        assert json.loads(result.stdout) == {
            "port": str(old_relay.port),
            "token": "tok",
            "adoHost": "",
        }


class TestGitCredentialCache:
    REQUEST = "protocol=https\nhost=github.com\nusername=alice\n\n"
    RESPONSE = "username=alice\npassword=fresh-token\n\n"

    def test_write_on_success_and_0600(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with _OneShotRelay(self.RESPONSE) as relay:
            result = _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST)

        assert result.returncode == 0
        assert result.stdout == self.RESPONSE
        assert relay.request.decode("utf-8") == self.REQUEST
        files = list(cache_dir.glob("*.gitcred"))
        assert len(files) == 1
        if os.name != "nt":
            assert stat.S_IMODE(files[0].stat().st_mode) == 0o600

    def test_piped_git_protocol_stdin_is_forwarded_to_relay(self, tmp_path):
        """Regression: the helper program must be passed with `python3 -c` so
        sys.stdin remains the git-credential protocol piped into `get`."""
        request = "protocol=https\nhost=example.com\n\n"
        response = "username=agent\npassword=relay-token\n\n"
        with _OneShotRelay(response) as relay:
            result = _run_git_cache(tmp_path / "cache", relay.port, 1500, request)

        assert result.returncode == 0
        assert result.stdout == response
        assert relay.request.decode("utf-8") == request

    def test_serves_from_cache_when_relay_down(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with _OneShotRelay(self.RESPONSE) as relay:
            assert _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST).returncode == 0

        result = _run_git_cache(cache_dir, 0, 1500, self.REQUEST)

        assert result.returncode == 0
        assert result.stdout == self.RESPONSE
        assert "served git credential from short-TTL cache" in result.stderr

    def test_serves_from_cache_when_endpoint_accepts_but_fetch_returns_empty(
        self, tmp_path
    ):
        """A dead reverse-forward far end can accept TCP and then serve no
        credential; cache fallback is driven by fetch failure, not ping."""
        cache_dir = tmp_path / "cache"
        with _OneShotRelay(self.RESPONSE) as relay:
            assert _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST).returncode == 0

        with _SilentRelay() as relay:
            result = _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST)

        assert result.returncode == 0
        assert result.stdout == self.RESPONSE
        assert "served git credential from short-TTL cache" in result.stderr

    def test_never_serves_past_ttl(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with _OneShotRelay(self.RESPONSE) as relay:
            assert _run_git_cache(cache_dir, relay.port, 1, self.REQUEST).returncode == 0
        cache_file = next(cache_dir.glob("*.gitcred"))
        lines = cache_file.read_text(encoding="utf-8").splitlines(keepends=True)
        cache_file.write_text("1\n" + "".join(lines[1:]), encoding="utf-8")

        result = _run_git_cache(cache_dir, 0, 1, self.REQUEST)

        assert result.returncode == 1
        assert result.stdout == ""

    def test_relay_preferred_over_cache(self, tmp_path):
        cache_dir = tmp_path / "cache"
        with _OneShotRelay("username=alice\npassword=old-token\n\n") as relay:
            assert _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST).returncode == 0

        with _OneShotRelay(self.RESPONSE) as relay:
            result = _run_git_cache(cache_dir, relay.port, 1500, self.REQUEST)

        assert result.returncode == 0
        assert result.stdout == self.RESPONSE
        assert "fresh-token" in next(cache_dir.glob("*.gitcred")).read_text(encoding="utf-8")

    def test_account_named_only_when_relay_caches_by_username(self, tmp_path):
        request = "protocol=https\nhost=github.com\n\n"
        caps = "capabilities=git-credential-username-cache\n\n"
        with _ScriptedRelay(caps, self.RESPONSE) as relay:
            result = _run_git_cache(
                tmp_path / "cache", relay.port, 1500, request, github_account="alice",
            )

        assert result.returncode == 0
        assert relay.requests[0] == b"capabilities\n\n"
        assert relay.requests[1].decode("utf-8") == (
            "protocol=https\nhost=github.com\nusername=alice\n\n"
        )

    def test_older_relay_never_receives_an_account(self, tmp_path):
        """An older relay caches by (protocol, host) only and answers the
        unknown capabilities action with nothing, so no account is named."""
        request = "protocol=https\nhost=github.com\n\n"
        with _ScriptedRelay("", self.RESPONSE) as relay:
            result = _run_git_cache(
                tmp_path / "cache", relay.port, 1500, request, github_account="alice",
            )

        assert result.returncode == 0
        assert relay.requests[1].decode("utf-8") == request

    def test_relay_outage_still_serves_the_selected_accounts_cached_credential(self, tmp_path):
        request = "protocol=https\nhost=github.com\n\n"
        caps = "capabilities=git-credential-username-cache\n\n"
        cache_dir = tmp_path / "cache"
        with _ScriptedRelay(caps, self.RESPONSE) as relay:
            assert _run_git_cache(
                cache_dir, relay.port, 1500, request, github_account="alice",
            ).returncode == 0

        result = _run_git_cache(cache_dir, 0, 1500, request, github_account="alice")
        assert result.returncode == 0
        assert result.stdout == self.RESPONSE
        assert "served git credential from short-TTL cache" in result.stderr
        other = _run_git_cache(cache_dir, 0, 1500, request, github_account="bob")
        assert other.returncode == 1 and other.stdout == ""  # never another account's
