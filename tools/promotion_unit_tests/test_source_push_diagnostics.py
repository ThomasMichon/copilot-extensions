"""In-memory publication diagnostics; no Git, credentials or provider requests."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest


def diagnostics(stdout="", stderr="", returncode=1):
    path = Path(__file__).resolve().parents[2] / (
        "plugins/agent-worktrees/src/agent_worktrees/pr_push_diagnostics.py"
    )
    spec = spec_from_file_location("_source_push_diagnostics", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.source_push_failure(SimpleNamespace(
        stdout=stdout, stderr=stderr, returncode=returncode,
    ))


def test_stdout_failure_survives_stderr_advisory():
    result = diagnostics("validation: rejected candidate", "LFS: advisory")
    assert "validation: rejected candidate" in result["error"]
    assert "LFS: advisory" in result["error"]
    assert result["diagnostics"] == {
        "schema": "agent-worktrees.source-push-diagnostics", "version": 1,
        "stage": "push", "returncode": 1,
        "stdout": "validation: rejected candidate", "stderr": "LFS: advisory",
        "stdout_truncated": False, "stderr_truncated": False,
    }


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_single_stream_failure_retains_the_other_empty_stream(stream):
    result = diagnostics(**{stream: "validation refused"})
    assert result["error"] == f"git ({stream}): validation refused"
    assert result["diagnostics"][stream] == "validation refused"
    other = "stderr" if stream == "stdout" else "stdout"
    assert result["diagnostics"][other] == ""


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("secret", [
    "https://user:fixture-password@example.invalid/repo?sig=fixture-signature",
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
    "opaque" * 10,
    "-----BEGIN PRIVATE KEY-----\nfixture-key\n-----END PRIVATE KEY-----",
    "Authorization: fixture-header\n fixture-folded-header",
    "\x1b[31mAuthoriz\x1b[0mation: fixture-color-header",
])
def test_credentials_never_escape_through_either_stream_or_legacy_error(stream, secret):
    result = diagnostics(**{stream: "validation failed\n" + secret + "\nend of check"})
    assert result["diagnostics"][stream].startswith("validation failed\n")
    assert result["diagnostics"][stream].endswith("\nend of check")
    assert "fixture" not in repr(result)
    assert "opaque" not in repr(result)
    assert "[REDACTED" in result["error"]


def test_redaction_precedes_independent_stream_bounds():
    secret_url = "https://example.invalid/" + "a" * 10000 + "?sig=fixture-signature"
    result = diagnostics("first\n" + "x\n" * 5000 + "last", secret_url)
    value = result["diagnostics"]
    assert len(value["stdout"]) <= 4096
    assert value["stdout"].startswith("first\n") and value["stdout"].endswith("last")
    assert value["stdout_truncated"] is True
    assert value["stderr"] == "[REDACTED]" and value["stderr_truncated"] is False
    assert "fixture-signature" not in result["error"]


@pytest.mark.parametrize("stdout,stderr", [("", ""), (" \n", "\t")])
def test_empty_diagnostics_do_not_invent_an_exit_status(stdout, stderr):
    result = diagnostics(stdout, stderr, None)
    assert result["error"] == "Source push failed"
    assert result["diagnostics"]["returncode"] is None
