"""In-memory publication diagnostics; no Git, credentials or provider requests."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn, cast

import pytest


def load(name: str, filename: str) -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "plugins/agent-worktrees/src/agent_worktrees" / filename
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def diagnostics(
    stdout: str = "", stderr: str = "", returncode: int | None = 1,
    timeout_streams: tuple[str, str] | None = None,
) -> dict[str, Any]:
    module = load("_source_push_diagnostics", "pr_push_diagnostics.py")
    return cast(dict[str, Any], module.source_push_failure(SimpleNamespace(
        stdout=stdout, stderr=stderr, returncode=returncode, timeout_streams=timeout_streams,
    )))


def test_stdout_failure_survives_stderr_advisory() -> None:
    result = diagnostics("validation: rejected candidate", "LFS: advisory")
    assert "validation: rejected candidate" in result["error"]
    assert "LFS: advisory" in result["error"]
    assert result["diagnostics"] == {
        "schema": "agent-worktrees.source-push-diagnostics", "version": 1,
        "stage": "push", "returncode": 1,
        "timed_out": False,
        "stdout": "validation: rejected candidate", "stderr": "LFS: advisory",
        "stdout_truncated": False, "stderr_truncated": False,
    }


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_single_stream_failure_retains_the_other_empty_stream(stream: str) -> None:
    result = diagnostics(
        stdout="validation refused" if stream == "stdout" else "",
        stderr="validation refused" if stream == "stderr" else "",
    )
    assert result["error"] == f"git ({stream}): validation refused"
    assert result["diagnostics"][stream] == "validation refused"
    other = "stderr" if stream == "stdout" else "stdout"
    assert result["diagnostics"][other] == ""


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("secret", [
    "https://user:fixture-password@example.invalid/repo?sig=fixture-signature",
    "https://u:'fixture-pass@example.invalid/r",
    "Authorization: Basic fixture-basic",
    "Proxy-Authorization: Bearer fixture-bearer",
    "http.extraheader=Authorization: fixture-header",
    "credential.helper=fixture-helper",
    'access_token="fixture-token"',
    '"client_secret": "fixture-client-secret"',
    "Set-Cookie: fixture-cookie",
    "X-API-Key: fixture-api-key",
    "Bearer fixture-bearer",
    "ghp_fixturegithubtoken",
    "access_token=" + "opaque" * 10,
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c3ludGhldGljX3NpZ25hdHVyZQ",
    "AKIAABCDEFGHIJKLMNOP",
    "-----BEGIN PRIVATE KEY-----\nfixture-key\n-----END PRIVATE KEY-----",
    "Authorization: fixture-header\n fixture-folded-header",
    "\x1b[31mAuthoriz\x1b[0mation: fixture-color-header",
])
def test_credentials_never_escape_through_either_stream_or_legacy_error(
    stream: str, secret: str,
) -> None:
    text = "validation failed\n" + secret + "\nend of check"
    result = diagnostics(
        stdout=text if stream == "stdout" else "", stderr=text if stream == "stderr" else "",
    )
    assert result["diagnostics"][stream].startswith("validation failed\n")
    assert result["diagnostics"][stream].endswith("\nend of check")
    assert "fixture" not in repr(result)
    assert "opaque" not in repr(result)
    assert "[REDACTED" in result["error"]


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("secret", [
    "remote: Authorization: fixture-header\nremote:  fixture-folded-header",
    "Authoriz\x9b31mation: fixture-color-header",
    "Authoriz\x9dterminal title\x9cation: fixture-title-header",
    '"client_secret":\n"fixture-client-secret"',
    '"credentials": {\n"value": "fixture-nested-secret"\n}',
    'client_secret="first\\"line\nfixture-tail"',
    '{"token":"x","credentials":{\n"value":"fixture-nested-secret"\n}}',
    '{"token":"x","credentials":[\n"fixture-nested-secret"\n]}',
    '{"token":"x","client_secret":\n"fixture-nested-secret"}',
    "hook couldn't authenticate; client_secret='first-line\nfixture-secret-tail'",
    'hook saw a " character; client_secret="first-line\nfixture-secret-tail"',
    "client_secret: |\n  first-line\n\n  fixture-secret-tail",
    "client_secret: >-\n  first-line\n\n  fixture-secret-tail",
])
def test_wrapped_and_multiline_credentials_remain_redacted(stream: str, secret: str) -> None:
    result = diagnostics(
        stdout=secret if stream == "stdout" else "", stderr=secret if stream == "stderr" else "",
    )
    assert "fixture" not in repr(result)
    assert "[REDACTED" in result["error"]


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("traced", [False, True])
def test_unclosed_credential_quotes_mask_continuation(
    stream: str, quote: str, traced: bool,
) -> None:
    secret = (
        f"+ export {quote}CLIENT_SECRET=first-line\nfixture-tail{quote}"
        if traced else f"client_secret={quote}first-line\nfixture-tail{quote}"
    )
    result = diagnostics(
        stdout=secret if stream == "stdout" else "", stderr=secret if stream == "stderr" else "",
    )
    assert "first-line" not in repr(result)
    assert "fixture-tail" not in repr(result)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("detail", [
    "plugins/agent-worktrees/src/agent_worktrees/pr_source_publication.py",
    "tools/promotion_unit_tests/test_source_push_diagnostics.py",
    "Refusing: 0123456789abcdef0123456789abcdef01234567 not an ancestor.",
    "! [rejected] 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef -> branch",
    "refs/heads/users/demo/my-feature-branch",
    "test_transport_timeout_preserves_independent_streams_without_retry",
])
def test_actionable_paths_refs_and_identifiers_survive(stream: str, detail: str) -> None:
    result = diagnostics(
        stdout=detail if stream == "stdout" else "", stderr=detail if stream == "stderr" else "",
    )
    assert result["diagnostics"][stream] == detail
    assert detail in result["error"]


def test_redaction_precedes_independent_stream_bounds() -> None:
    secret_url = "https://example.invalid/" + "a" * 10000 + "?sig=fixture-signature"
    result = diagnostics("first\n" + "x\n" * 5000 + "last", secret_url)
    value = result["diagnostics"]
    assert len(value["stdout"]) <= 4096
    assert value["stdout"].startswith("first\n") and value["stdout"].endswith("last")
    assert value["stdout_truncated"] is True
    assert value["stderr"] == "[REDACTED]" and value["stderr_truncated"] is False
    assert "fixture-signature" not in result["error"]


def test_long_non_assignment_key_is_processed_without_backtracking() -> None:
    result = diagnostics("validation: failed\n" + "validate-token-" * 4096 + "\nend of check")
    value = result["diagnostics"]
    assert value["stdout_truncated"] and len(value["stdout"]) <= 4096
    assert value["stdout"].startswith("validation: failed\nvalidate-token-")
    assert value["stdout"].endswith("\nend of check")


def test_many_scalar_assignments_do_not_hide_a_multiline_credential() -> None:
    text = "token=x;" * 4096 + '"credentials":{\n"value":"fixture-nested-secret"\n}'
    result = diagnostics(text, text)
    assert "fixture" not in repr(result)


@pytest.mark.parametrize("stdout,stderr", [("", ""), (" \n", "\t")])
def test_empty_diagnostics_do_not_invent_an_exit_status(stdout: str, stderr: str) -> None:
    result = diagnostics(stdout, stderr, None)
    assert result["error"] == "Source push failed"
    assert result["diagnostics"]["returncode"] is None


@pytest.mark.parametrize("mode", ["text", "bytes", "empty"])
def test_transport_timeout_preserves_independent_streams_without_retry(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    package = "_source_push_transport_units"
    parent = ModuleType(package)
    parent.__path__ = []
    monkeypatch.setitem(sys.modules, package, parent)
    stdout = "stdout-first\n" + "stdout row\n" * 1000 + "stdout-last"
    stderr = "stderr-first\n" + "stderr row\n" * 1000 + "stderr-last"
    calls: list[str] = []

    def fail(*args: object, **kwargs: object) -> NoReturn:
        calls.append("push")
        raise subprocess.TimeoutExpired(
            "git push", 30,
            output=None if mode == "empty" else stdout.encode() if mode == "bytes" else stdout,
            stderr=None if mode == "empty" else stderr.encode() if mode == "bytes" else stderr,
        )

    def push_result(**values: Any) -> SimpleNamespace:
        return SimpleNamespace(**({
            "returncode": None, "stdout": "", "stderr": "", "timeout_streams": None,
        } | values))

    for suffix, attributes in (
        ("git_ops", {"git": fail, "_auth_config_args": lambda *a, **k: [], "PushResult": push_result}),
        ("git_acquisition_budget", {}),
        ("push_timeout", {"DEFAULT_PUSH_TIMEOUT": 30, "message": lambda *a: "legacy combined output"}),
        ("github_credentials", {"GitAuthArgs": list}),
    ):
        stub = ModuleType(package + "." + suffix)
        for key, value in attributes.items():
            setattr(stub, key, value)
        monkeypatch.setitem(sys.modules, stub.__name__, stub)
    transport = load(package + ".transport", "git_push_transport.py")
    pushed = transport.push("origin", "HEAD:refs/heads/fix", cwd=Path("fixture"))
    result = diagnostics(
        pushed.stdout, pushed.stderr, pushed.returncode, timeout_streams=pushed.timeout_streams,
    )
    value = result["diagnostics"]
    assert calls == ["push"]
    assert value["returncode"] is None
    assert value["timed_out"] and "timed out" in result["error"]
    assert "legacy combined output" not in repr(result)
    if mode == "empty":
        assert value["stdout"] == value["stderr"] == "" and not value["stderr_truncated"]
    else:
        assert value["stdout_truncated"] and value["stderr_truncated"]
        assert len(value["stdout"]) <= 4096 and len(value["stderr"]) <= 4096
        assert value["stdout"].startswith("stdout-first") and value["stdout"].endswith("stdout-last")
        assert "stderr-first" in value["stderr"] and value["stderr"].endswith("stderr-last")
