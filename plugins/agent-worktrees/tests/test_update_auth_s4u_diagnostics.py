import json
import os
import shlex
from pathlib import Path

import pytest

from agent_worktrees import _git_credential_route as router
from agent_worktrees import output
from agent_worktrees import update_auth as auth
from agent_worktrees import update_auth_context as context
from agent_worktrees import update_auth_diagnostics as diag
from agent_worktrees import update_auth_process as process

CANARY = "synthetic-credential-canary"
REQUEST = "protocol=https\nhost=example.test\npath=team/project\n\n"


def _vault(reason: str, owner: str = "reachable", cache: str = "readable") -> str:
    return diag.VAULT_MARKER + json.dumps({
        "reason": reason, "owner_reachability": owner, "protected_cache": cache,
    }) + "\n"


def _report(
    *, chain: str = "", urlmatch: str | None = None, fill: process.Result | None = None,
    provider: process.Result | None = None, expected: str | None = None,
) -> auth.AuthReport:
    source = auth.source("anchor", "https://example.test/team/project.git", purpose="anchor")
    assert source is not None

    def run(argv: list[str], **kwargs: dict[str, str]) -> process.Result:
        if argv[:2] == ["git", "config"]:
            if "--get-urlmatch" in argv:
                assert argv[-1] == source.url
                assert "CE_UPDATE_AUTH_DIAGNOSTICS" not in kwargs["env"]
                return process.Result(0, urlmatch) if urlmatch is not None else process.Result(1)
            return process.Result(0, chain)
        if argv[:2] == ["git", "ls-remote"]:
            return process.Result(1)
        if argv == ["git", "credential", "fill"]:
            assert kwargs["env"]["CE_UPDATE_AUTH_DIAGNOSTICS"] == "1"
            assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
            assert kwargs["env"]["GCM_INTERACTIVE"] == "never"
            return fill if fill is not None else process.Result(1)
        if argv[:3] == ["gh", "auth", "token"]:
            return process.Result(1)
        if argv[:2] == ["gh", "api"] or "agent_worktrees.update_auth_probe" in argv:
            assert provider is not None
            return provider
        raise AssertionError(argv)

    return auth.report([source], env={}, account_for=lambda _: expected, runner=run)


@pytest.mark.parametrize("interactive", [True, False])
def test_report_distinguishes_interactive_and_scheduled_callers(
    monkeypatch: pytest.MonkeyPatch, interactive: bool,
) -> None:
    monkeypatch.setattr(diag, "_IS_WINDOWS", True)
    monkeypatch.setattr(diag, "_windows_interactive", lambda: interactive)
    report = _report(
        chain="manager\0",
        urlmatch=f"store\0\0!\"C:/Synthetic Path/agent-vault.cmd\" git-credential {CANARY}\0",
        fill=process.Result(1, stderr=_vault("owner_unreachable", "access_denied", "unknown")),
    )
    assert report.results[0].diagnostics == {
        "caller_context": "interactive" if interactive else "noninteractive_session0",
        "helpers": ["agent-vault"], "helper_selected": "agent-vault",
        "owner_reachability": "access_denied", "protected_cache": "unknown", "reason": "owner_unreachable",
    }


@pytest.mark.parametrize("chain,urlmatch,stderr,outer_timeout,reason,status,selected,owner,cache", [
    ("store\0", "\0", "", False, "no_helper_selected", "denied", "none", "not_applicable", "not_applicable"),
    ("!agent-vault git-credential\0", None, _vault("protected_cache_unavailable", cache="unreadable"),
     False, "protected_cache_unavailable", "denied", "agent-vault", "reachable", "unreadable"),
    ("manager\0", None, "", True, "helper_timeout", "timeout", "gcm", "not_applicable", "not_applicable"),
    ("!agent-vault git-credential\0", None, _vault("helper_timeout", "timeout", "unknown"),
     False, "helper_timeout", "timeout", "agent-vault", "timeout", "unknown"),
    ("!agent-vault git-credential\0", None, "", False, "helper_empty", "denied", "agent-vault", "unknown", "unknown"),
    ("!agent-vault git-credential\0", None, _vault("host_not_allowed"),
     False, "host_not_allowed", "denied", "agent-vault", "reachable", "readable"),
])
def test_fill_failure_diagnostics(
    chain: str, urlmatch: str | None, stderr: str, outer_timeout: bool,
    reason: str, status: str, selected: str, owner: str, cache: str,
) -> None:
    report = _report(chain=chain, urlmatch=urlmatch, fill=process.Result(1, stderr=stderr, timed_out=outer_timeout))
    item = report.results[0]
    assert item.status == "auth_required"
    assert item.alternative == {"method": "fill", "status": status, "reason": reason}
    assert item.diagnostics is not None
    assert item.diagnostics["helper_selected"] == selected
    assert item.diagnostics["owner_reachability"] == owner
    assert item.diagnostics["protected_cache"] == cache


@pytest.mark.parametrize("native,provider,expected,status,reason", [
    (False, process.Result(1, stderr=CANARY), None, "denied", "provider_denied"),
    (False, process.Result(0, "another-account"), "mapped-account", "mismatch", "account_mismatch"),
    (False, process.Result(None, timed_out=True, stderr=CANARY), None, "timeout", "provider_timeout"),
    (True, process.Result(0, '{"status":"denied"}'), None, "denied", "provider_denied"),
    (True, process.Result(None, missing=True), None, "unavailable", "provider_unavailable"),
])
def test_a_provider_rejection_is_not_a_helper_failure(
    native: bool, provider: process.Result, expected: str | None, status: str, reason: str,
) -> None:
    credential = (
        f"authtype=Bearer\ncredential={CANARY}\n"
        if native else f"username=user\n{router.SECRET_KEY}={CANARY}\n"
    )
    report = _report(chain="manager-core\0", expected=expected, provider=provider,
                     fill=process.Result(0, credential))
    item = report.results[0]
    assert item.diagnostics is not None and item.alternative is not None
    assert item.diagnostics["reason"] == reason
    assert item.alternative["method"] == "fill"
    assert item.alternative["status"] == status
    assert item.alternative["reason"] == reason
    assert item.status == ("mismatch" if status == "mismatch" else "auth_required")
    assert CANARY not in json.dumps(report.summary())


def test_nested_timeout_reaches_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(process, "run", lambda *_, **_kw: process.Result(1, stderr=CANARY, timed_out=True))
    assert router.run_chain("get", REQUEST, {"CE_UPDATE_AUTH_DIAGNOSTICS": "1"}) == ""
    marker = capsys.readouterr().err
    assert marker == 'ce-update-auth-route: {"reason":"helper_timeout"}\n'
    result = _report(chain="manager\0", fill=process.Result(1, stderr=marker)).results[0]
    assert result.alternative == {"method": "fill", "status": "timeout", "reason": "helper_timeout"}


def test_real_router_replay_forwards_only_valid_closed_markers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    valid = _vault("owner_unreachable", "access_denied", "unknown")
    malicious = (
        CANARY + "\n"
        + _vault(CANARY)
        + valid.replace('"reason":', f'"extra":"{CANARY}","reason":')
        + valid.replace('"reason":', '"reason":"helper_timeout","reason":')
        + diag.ROUTE_MARKER + json.dumps({"reason": CANARY}) + "\n"
    )
    helper = "!f() { printf '%s' " + shlex.quote(malicious + valid) + " >&2; }; f"
    env = {
        key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        if key in os.environ
    }
    env.update({
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": helper,
        "CE_UPDATE_AUTH_DIAGNOSTICS": "1",
    })
    assert router.run_chain("get", REQUEST, env) == ""
    stderr = capsys.readouterr().err
    assert stderr == diag.VAULT_MARKER + '{"owner_reachability":"access_denied",' \
        '"protected_cache":"unknown","reason":"owner_unreachable"}\n'
    env.pop("CE_UPDATE_AUTH_DIAGNOSTICS")
    assert router.run_chain("get", REQUEST, env) == ""
    assert not capsys.readouterr().err


def test_denial_stays_fail_closed_and_rendering_never_exposes_helper_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _report(chain=f"!custom-helper {CANARY}\0manager\0manager-core\0",
                     fill=process.Result(1, stderr=_vault(CANARY) + CANARY))
    assert not report.summary()["all_ok"]
    item = report.results[0]
    assert item.status == "auth_required"
    assert item.diagnostics is not None
    assert item.diagnostics["helpers"] == ["custom", "gcm"]
    overlay = auth.fallback(report)
    assert overlay is not None
    assert json.loads(overlay.variables["CE_UPDATE_AUTH_ROUTES"])[item.source.route_key] == {"method": "deny"}
    summary = json.dumps(item.summary())
    assert "helper_chain" not in item.summary() and CANARY not in summary
    messages: list[str] = []
    monkeypatch.setattr(output, "info", messages.append)
    monkeypatch.setattr(output, "warn", messages.append)
    context.describe(report)
    detail = next(line for line in messages if "reason=" in line)
    assert all(term in detail for term in (
        "reason=helper_empty", "caller_context=", "helper_selected=gcm",
        "owner_reachability=not_applicable", "protected_cache=not_applicable",
    ))
    assert CANARY not in "\n".join(messages)
