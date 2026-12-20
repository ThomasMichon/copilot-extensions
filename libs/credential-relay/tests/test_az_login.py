"""Tests for the Azure CLI token credential source."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from credential_relay.sources.az_login import (
    AzLoginSource,
    _EXPIRY_SAFETY_MARGIN,
    _to_scope,
)


@pytest.fixture(autouse=True)
def unit_cli_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    def argv(rest: list[str]) -> list[str]:
        return ["synthetic-az-unit-only", *rest]

    monkeypatch.setattr("agent_procutil._is_windows", lambda: False)
    monkeypatch.setattr("credential_relay.sources.az_login._az_argv", argv)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_az_response(
    token: str = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.test",
    expires_on: int | str | None = None,
    tenant: str = "test-tenant-id",
) -> str:
    """Build a realistic az CLI JSON response."""
    if expires_on is None:
        expires_on = int(time.time()) + 3600
    data = {
        "accessToken": token,
        "expiresOn": str(expires_on) if isinstance(expires_on, int) else expires_on,
        "expires_on": expires_on if isinstance(expires_on, int) else None,
        "subscription": "sub-id",
        "tenant": tenant,
        "tokenType": "Bearer",
    }
    # Remove None values
    data = {k: v for k, v in data.items() if v is not None}
    return json.dumps(data)


def _mock_process(stdout: str = "", stderr: str = "", returncode: int = 0) -> MagicMock:
    """Create a mock async subprocess."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(
        return_value=(stdout.encode(), stderr.encode())
    )
    return proc


# ---------------------------------------------------------------------------
# Basic Behavior
# ---------------------------------------------------------------------------
class TestAzLoginSourceBasic:

    @pytest.mark.asyncio
    async def test_required_job_failure_returns_unavailable(self) -> None:
        source = AzLoginSource(allowed_resources=["https://management.azure.com/"])
        with patch(
            "credential_relay.sources.az_login.spawn_in_kill_on_close_job",
            new=AsyncMock(side_effect=RuntimeError("Job assignment failed")),
        ) as spawn:
            result = await source.resolve(
                "get-azure-token", {"resource": "https://management.azure.com/"},
            )
        assert result is None
        assert spawn.await_args is not None
        assert spawn.await_args.kwargs["require_job"] is True
        assert not source._cache

    def test_name(self) -> None:
        source = AzLoginSource()
        assert source.name == "az-login"

    def test_supports_get_azure_token(self) -> None:
        source = AzLoginSource()
        assert source.supports("get-azure-token", {}) is True

    def test_does_not_support_other_actions(self) -> None:
        source = AzLoginSource()
        assert source.supports("get", {}) is False
        assert source.supports("get-github-token", {}) is False
        assert source.supports("store", {}) is False
        assert source.supports("fill", {}) is False

    @pytest.mark.asyncio
    async def test_missing_resource_returns_none(self) -> None:
        source = AzLoginSource(allowed_resources=["https://management.azure.com/"])
        result = await source.resolve("get-azure-token", {})
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_resource_returns_none(self) -> None:
        source = AzLoginSource(allowed_resources=["https://management.azure.com/"])
        result = await source.resolve("get-azure-token", {"resource": ""})
        assert result is None


# ---------------------------------------------------------------------------
# Resource Allowlist
# ---------------------------------------------------------------------------
class TestAzLoginResourceAllowlist:

    @pytest.mark.asyncio
    async def test_disallowed_resource_denied(self) -> None:
        """#4367: a denial is an explicit, wire-visible response -- not a
        bare ``None`` a caller can't distinguish from an unreachable relay
        or an internal error."""
        source = AzLoginSource(allowed_resources=["https://management.azure.com/"])
        result = await source.resolve(
            "get-azure-token",
            {"resource": "https://graph.microsoft.com/"},
        )
        assert result is not None
        assert "error=access_denied" in result
        assert "reason=resource_not_allowed" in result
        # Never echoes the allowlist contents back to the requesting client.
        assert "management.azure.com" not in result

    @pytest.mark.asyncio
    async def test_no_allowed_resources_denies_all(self) -> None:
        source = AzLoginSource(allowed_resources=[])
        result = await source.resolve(
            "get-azure-token",
            {"resource": "https://management.azure.com/"},
        )
        assert result is not None
        assert "error=access_denied" in result

    @pytest.mark.asyncio
    async def test_normalized_form_allowed(self) -> None:
        """Allowlist normalizes trailing slash + /.default (same resource).

        ``https://management.azure.com`` / ``.../`` / ``.../.default`` are the
        same resource in different URL forms, so an allowlist entry in one form
        matches a request in another. (Denied requests short-circuit before az;
        an allowed one would proceed to az, so we only assert it passes the
        allowlist gate by checking a *different* resource is denied below.)
        """
        source = AzLoginSource(
            allowed_resources=["https://management.azure.com/"]
        )
        assert source._is_allowed("https://management.azure.com") is True
        assert source._is_allowed("https://management.azure.com/.default") is True

    @pytest.mark.asyncio
    async def test_different_resource_denied(self) -> None:
        """A genuinely different resource is still denied (no glob/prefix)."""
        source = AzLoginSource(
            allowed_resources=["https://management.azure.com/"]
        )
        assert source._is_allowed("https://storage.azure.com/") is False
        result = await source.resolve(
            "get-azure-token",
            {"resource": "https://storage.azure.com/"},
        )
        assert result is not None
        assert "error=access_denied" in result

    @pytest.mark.asyncio
    async def test_wildcard_allows_any_scope(self) -> None:
        """``*`` permits any scope (the codespace any-AAD-scope policy)."""
        source = AzLoginSource(allowed_resources=["*"])
        assert source._is_allowed("https://storage.azure.com/.default") is True
        assert source._is_allowed("https://anything.example.com/.default") is True


# ---------------------------------------------------------------------------
# Successful Resolution
# ---------------------------------------------------------------------------
class TestAzLoginResolution:

    @pytest.mark.asyncio
    async def test_successful_token_resolution(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        az_output = _make_az_response(
            token="test-token-123",
            tenant="my-tenant",
        )
        proc = _mock_process(stdout=az_output)

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert result is not None
        assert "token=test-token-123" in result
        assert "host=management.azure.com" in result
        assert "protocol=https" in result
        assert "tenant=my-tenant" in result
        assert result.endswith("\n\n")

    @pytest.mark.asyncio
    async def test_resolution_with_tenant_field(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        az_output = _make_az_response()
        proc = _mock_process(stdout=az_output)

        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            await source.resolve(
                "get-azure-token",
                {"resource": resource, "tenant": "specific-tenant"},
            )

        # Verify --tenant was passed to az CLI
        call_args = mock_exec.call_args
        args = call_args[0] if call_args[0] else call_args.args
        assert "--tenant" in args
        assert "specific-tenant" in args

    @pytest.mark.asyncio
    async def test_scope_field_uses_az_scope(self) -> None:
        """A ``scope`` field (official azure-auth-helper contract) -> az --scope."""
        scope = "https://storage.azure.com/.default"
        source = AzLoginSource(allowed_resources=["*"])

        proc = _mock_process(stdout=_make_az_response(token="scoped-tok"))
        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            result = await source.resolve("get-azure-token", {"scope": scope})

        call_args = mock_exec.call_args
        args = call_args[0] if call_args[0] else call_args.args
        assert "--scope" in args
        assert scope in args
        assert "--resource" not in args
        assert result is not None and "token=scoped-tok" in result


# ---------------------------------------------------------------------------
# Error Handling
# ---------------------------------------------------------------------------
class TestAzLoginErrors:

    @pytest.mark.asyncio
    async def test_az_cli_not_found(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=FileNotFoundError("az not found"),
        ):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_az_cli_failure(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        proc = _mock_process(
            stderr="ERROR: Please run 'az login'",
            returncode=1,
        )

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_az_cli_timeout(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        stopped = asyncio.Event()

        async def slow_communicate() -> tuple[bytes, bytes]:
            await stopped.wait()
            return (b"", b"")

        proc = MagicMock()
        proc.returncode = None
        proc.communicate = slow_communicate
        proc.kill.side_effect = lambda: stopped.set()

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
                timeout=0.01,
            )

        assert result is None
        proc.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_json_response(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        proc = _mock_process(stdout="not valid json at all")

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_empty_access_token(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        proc = _mock_process(stdout=json.dumps({"accessToken": ""}))

        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert result is None


class TestSingleFlightAndGhAuthCaching:

    @pytest.mark.asyncio
    async def test_az_login_single_flights_concurrent_cold_misses(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])
        calls = 0

        async def slow_exec(*_args: object, **_kwargs: object) -> MagicMock:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return _mock_process(stdout=_make_az_response(token=f"tok-{calls}"))

        with patch("asyncio.create_subprocess_exec", side_effect=slow_exec):
            results = await asyncio.gather(
                source.resolve("get-azure-token", {"resource": resource}),
                source.resolve("get-azure-token", {"resource": resource}),
                source.resolve("get-azure-token", {"resource": resource}),
            )

        assert calls == 1
        assert all(r is not None and "token=tok-1" in r for r in results)

    @pytest.mark.asyncio
    async def test_gh_auth_caches_single_flights_and_expires(self) -> None:
        from credential_relay.sources.gh_auth import GhAuthSource

        source = GhAuthSource(account="alice", github_hosts=["github.com"], cache_ttl_seconds=0.08)
        calls = 0

        async def slow_gh(*_args: object, **_kwargs: object) -> MagicMock:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return _mock_process(stdout=f"gho_tok_{calls}\n")

        with patch("asyncio.create_subprocess_exec", side_effect=slow_gh):
            first_batch = await asyncio.gather(
                source.resolve("get-github-token", {"host": "github.com"}),
                source.resolve("get-github-token", {"host": "github.com"}),
            )
            cached_hit = await source.resolve("get-github-token", {"host": "github.com"})
            assert calls == 1
            assert all(r is not None and "token=gho_tok_1" in r for r in (*first_batch, cached_hit))
            await asyncio.sleep(0.11)
            refreshed = await source.resolve("get-github-token", {"host": "github.com"})
            assert calls == 2
            assert refreshed is not None and "token=gho_tok_2" in refreshed

    @pytest.mark.asyncio
    async def test_gh_auth_unbound_hostless_request_bypasses_cache(self) -> None:
        from credential_relay.sources.gh_auth import GhAuthSource

        source = GhAuthSource(account=None, github_hosts=["github.com"], cache_ttl_seconds=60.0)
        calls = 0

        async def next_gh(*_args: object, **_kwargs: object) -> MagicMock:
            nonlocal calls
            calls += 1
            return _mock_process(stdout=f"gho_ambient_{calls}\n")

        with patch("asyncio.create_subprocess_exec", side_effect=next_gh):
            r1 = await source.resolve("get-github-token", {"host": "github.com"})
            r2 = await source.resolve("get-github-token", {})
            assert calls == 2
            assert r1 is not None and "token=gho_ambient_1" in r1
            assert r2 is not None and "token=gho_ambient_2" in r2

    @pytest.mark.asyncio
    async def test_account_relay_reuses_gh_source_instance(self, tmp_path: Path) -> None:
        from credential_relay.account_relay import AccountRelay

        policy = tmp_path / "policy.json"
        policy.write_text("{}", encoding="utf-8")
        relay = AccountRelay(str(policy))
        s1 = relay._gh_source_for("alice", "github.com")
        s2 = relay._gh_source_for("alice", "GITHUB.COM")
        s3 = relay._gh_source_for("bob", "github.com")
        assert s1 is s2
        assert s1 is not s3


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------
class TestAzLoginCaching:

    @pytest.mark.asyncio
    async def test_successful_response_is_cached(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        future_expiry = int(time.time()) + 7200  # 2 hours
        az_output = _make_az_response(expires_on=future_expiry)
        proc = _mock_process(stdout=az_output)

        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            result1 = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )
            result2 = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        # Should only call az CLI once (second call hits cache)
        assert mock_exec.call_count == 1
        assert result1 == result2

    @pytest.mark.asyncio
    async def test_different_resources_have_separate_cache(self) -> None:
        resources = [
            "https://management.azure.com/",
            "https://graph.microsoft.com/",
        ]
        source = AzLoginSource(allowed_resources=resources)

        az_output1 = _make_az_response(token="mgmt-token")
        az_output2 = _make_az_response(token="graph-token")

        call_count = 0

        async def mock_exec(*args: object, **kwargs: object) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _mock_process(stdout=az_output1)
            return _mock_process(stdout=az_output2)

        with patch("asyncio.create_subprocess_exec", side_effect=mock_exec):
            r1 = await source.resolve(
                "get-azure-token",
                {"resource": resources[0]},
            )
            r2 = await source.resolve(
                "get-azure-token",
                {"resource": resources[1]},
            )

        assert r1 is not None
        assert r2 is not None
        assert "mgmt-token" in r1
        assert "graph-token" in r2
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_different_tenants_have_separate_cache(self) -> None:
        resource = "https://management.azure.com/"
        source = AzLoginSource(allowed_resources=[resource])

        az_output1 = _make_az_response(token="tenant1-token", tenant="t1")
        az_output2 = _make_az_response(token="tenant2-token", tenant="t2")

        call_count = 0

        async def mock_exec(*args: object, **kwargs: object) -> MagicMock:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _mock_process(stdout=az_output1)
            return _mock_process(stdout=az_output2)

        with patch("asyncio.create_subprocess_exec", side_effect=mock_exec):
            r1 = await source.resolve(
                "get-azure-token",
                {"resource": resource, "tenant": "t1"},
            )
            r2 = await source.resolve(
                "get-azure-token",
                {"resource": resource, "tenant": "t2"},
            )

        assert r1 is not None
        assert r2 is not None
        assert "tenant1-token" in r1
        assert "tenant2-token" in r2
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_expired_token_not_served_from_cache(self) -> None:
        resource = "https://management.azure.com/"
        # Use a very short TTL override so the cache expires quickly
        source = AzLoginSource(
            allowed_resources=[resource],
            cache_ttl_override=0.01,
        )

        az_output = _make_az_response(token="token-v1")
        proc = _mock_process(stdout=az_output)

        with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
            await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )
            # Wait for cache to expire
            await asyncio.sleep(0.02)

            az_output2 = _make_az_response(token="token-v2")
            proc2 = _mock_process(stdout=az_output2)
            mock_exec.return_value = proc2

            r2 = await source.resolve(
                "get-azure-token",
                {"resource": resource},
            )

        assert mock_exec.call_count == 2
        assert r2 is not None
        assert "token-v2" in r2


# ---------------------------------------------------------------------------
# Expiry Parsing
# ---------------------------------------------------------------------------
class TestAzLoginExpiryParsing:

    def test_epoch_integer_expiry(self) -> None:
        source = AzLoginSource()
        future = int(time.time()) + 7200
        result = source._compute_cache_expiry({"expires_on": future})
        assert abs(result - (future - _EXPIRY_SAFETY_MARGIN)) < 2

    def test_epoch_string_expiry(self) -> None:
        source = AzLoginSource()
        future = int(time.time()) + 7200
        result = source._compute_cache_expiry({"expiresOn": str(future)})
        assert abs(result - (future - _EXPIRY_SAFETY_MARGIN)) < 2

    def test_iso_datetime_expiry(self) -> None:
        source = AzLoginSource()
        result = source._compute_cache_expiry(
            {"expiresOn": "2099-01-15 12:00:00.000000"}
        )
        # Should be far in the future minus safety margin
        assert result > time.time()

    def test_missing_expiry_uses_fallback(self) -> None:
        source = AzLoginSource()
        result = source._compute_cache_expiry({})
        # Fallback is ~55 minutes from now (3600 - 300)
        expected = time.time() + 3600 - _EXPIRY_SAFETY_MARGIN
        assert abs(result - expected) < 5

    def test_unparseable_expiry_uses_fallback(self) -> None:
        source = AzLoginSource()
        result = source._compute_cache_expiry({"expiresOn": "not-a-date"})
        expected = time.time() + 3600 - _EXPIRY_SAFETY_MARGIN
        assert abs(result - expected) < 5

    def test_ttl_override(self) -> None:
        source = AzLoginSource(cache_ttl_override=60.0)
        result = source._compute_cache_expiry(
            {"expires_on": int(time.time()) + 99999}
        )
        expected = time.time() + 60.0
        assert abs(result - expected) < 2


# ---------------------------------------------------------------------------
# Scope Normalization (#77)
# ---------------------------------------------------------------------------
class TestToScope:
    """A bare resource must become ``<resource>/.default`` for ``az --scope``."""

    ADO = "499b84ac-1321-427f-aa17-267ca6975798"

    def test_bare_guid_gets_default(self) -> None:
        assert _to_scope(self.ADO) == f"{self.ADO}/.default"

    def test_resource_uri_no_path_gets_default(self) -> None:
        assert _to_scope("https://storage.azure.com") == (
            "https://storage.azure.com/.default"
        )

    def test_resource_uri_trailing_slash_gets_default(self) -> None:
        assert _to_scope("https://storage.azure.com/") == (
            "https://storage.azure.com/.default"
        )

    def test_api_uri_resource_gets_default(self) -> None:
        assert _to_scope(f"api://{self.ADO}") == f"api://{self.ADO}/.default"

    def test_already_default_scope_unchanged(self) -> None:
        s = "https://storage.azure.com/.default"
        assert _to_scope(s) == s

    def test_specific_scope_path_unchanged(self) -> None:
        s = "https://storage.azure.com/user_impersonation"
        assert _to_scope(s) == s

    def test_guid_default_scope_unchanged(self) -> None:
        s = f"{self.ADO}/.default"
        assert _to_scope(s) == s

    def test_empty_unchanged(self) -> None:
        assert _to_scope("") == ""

    @pytest.mark.asyncio
    async def test_bare_guid_scope_calls_az_with_default(self) -> None:
        """The #77 regression: a bare ADO GUID scope -> ``az --scope <guid>/.default``."""
        source = AzLoginSource(allowed_resources=["*"])
        proc = _mock_process(stdout=_make_az_response(token="ado-bearer"))
        with patch(
            "asyncio.create_subprocess_exec", return_value=proc
        ) as mock_exec:
            result = await source.resolve(
                "get-azure-token", {"scope": self.ADO}
            )
        call_args = mock_exec.call_args
        args = call_args[0] if call_args[0] else call_args.args
        assert "--scope" in args
        assert f"{self.ADO}/.default" in args
        # the bare GUID must NOT be passed as-is (that is what az rejects)
        assert self.ADO not in [a for a in args if a != f"{self.ADO}/.default"]
        assert result is not None and "token=ado-bearer" in result

    @pytest.mark.asyncio
    async def test_not_logged_in_error_returns_none(self) -> None:
        """The 'please explicitly log in' az failure resolves to None (loud log)."""
        source = AzLoginSource(allowed_resources=["*"])
        proc = _mock_process(
            stderr=(
                "ERROR: ... Status_IncorrectConfiguration ... Please explicitly "
                f"log in with:\naz login --scope {self.ADO}"
            ),
            returncode=1,
        )
        with patch("asyncio.create_subprocess_exec", return_value=proc):
            result = await source.resolve(
                "get-azure-token", {"scope": f"{self.ADO}/.default"}
            )
        assert result is None
