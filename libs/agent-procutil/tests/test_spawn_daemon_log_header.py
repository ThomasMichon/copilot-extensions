"""spawn_daemon's launch header is one line and never fails to encode.

POSIX paths may legally carry undecodable bytes (lone surrogates under
``surrogateescape``) or line breaks; neither may stop the daemon launching or
split the durable one-line header.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any
from unittest.mock import Mock

import pytest

import agent_procutil as pu

STAMP = "2026-01-01T00:00:00+0000"


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("dir\udcff", b"dir\\udcff"),
        ("dir\nnext", b"dir\\nnext"),
        ("dir\r\nnext", b"dir\\r\\nnext"),
        ("dir\u2028next", b"dir\\u2028next"),
        ("dir\x1b[0m", b"dir\\x1b[0m"),
    ],
)
@pytest.mark.parametrize("field", ["cwd", "executable"])
def test_daemon_log_header_escapes_awkward_fields(field: str, raw: str, escaped: bytes) -> None:
    fields = {"cwd": "/srv/daemon", "executable": "py"}
    fields[field] = raw

    header = pu._daemon_log_header(STAMP, fields["cwd"], fields["executable"], None)

    _assert_one_line(header)
    assert f"{field}=".encode() + escaped in header


@pytest.mark.parametrize(
    ("raw", "rendered"),
    [
        ("svc\udcff", b"display=svc\\udcff\n"),
        ("svc\x1b[0m", b"display=svc\\x1b[0m\n"),
        ("svc\r\nserve\u2028x", b"display=svc serve x\n"),
    ],
)
def test_daemon_log_header_display_label_is_one_encodable_line(raw: str, rendered: bytes) -> None:
    header = pu._daemon_log_header(STAMP, "/srv/daemon", "py", raw)

    _assert_one_line(header)
    assert header.endswith(rendered)


def _assert_one_line(header: bytes) -> None:
    assert header.endswith(b"\n")
    assert header.count(b"\n") == 1 and b"\r" not in header
    assert len(header.decode("utf-8").splitlines()) == 1


def test_daemon_log_header_keeps_ordinary_fields_verbatim() -> None:
    header = pu._daemon_log_header(STAMP, r"C:\srv\däemon", "/usr/bin/py", "svc  serve")
    assert header == (
        f"{STAMP} spawn_daemon cwd=C:\\srv\\däemon executable=/usr/bin/py display=svc serve\n"
    ).encode()


def test_spawn_daemon_launches_with_undecodable_or_multiline_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared_mock_daemon: None,
) -> None:
    from agent_procutil import daemon_broker

    monkeypatch.setattr(daemon_broker, "caller_in_job", lambda: False)
    calls: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> Mock:
        calls.append(list(argv))
        return Mock(pid=4242)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.delenv(pu._JOB_SCOPES_ENV, raising=False)
    executable = "/opt/svc\udcff\nbin"
    log_path = tmp_path / "d.log"

    # Native creation route: Windows durable launches go through WMI (#12117).
    pu.spawn_daemon(
        [executable, "serve"], cwd=tmp_path, log_path=log_path, breakaway=(os.name != "nt"),
    )

    assert calls == [[executable, "serve"]], "the child still gets the real executable"
    data = log_path.read_bytes()
    header = data.splitlines(keepends=True)[0]
    _assert_one_line(header)
    assert data.count(b"spawn_daemon cwd=") == 1
    assert b"executable=/opt/svc\\udcff\\nbin" in header


@pytest.mark.parametrize("witness_key", ["UPDATE_DRIVER_WITNESS", "Update_Driver_Witness"])
@pytest.mark.parametrize("explicit_env", [False, True])
def test_spawn_daemon_strips_ephemeral_update_driver_witness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared_mock_daemon: None,
    witness_key: str,
    explicit_env: bool,
) -> None:
    from agent_procutil import daemon_broker

    monkeypatch.setattr(daemon_broker, "caller_in_job", lambda: False)
    seen_envs: list[dict[str, str]] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> Mock:
        seen_envs.append(dict(kwargs["env"]))
        return Mock(pid=4243)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    monkeypatch.delenv(pu._JOB_SCOPES_ENV, raising=False)
    witness = '{"version":1,"request_id":"req-ephemeral"}'
    monkeypatch.setenv("KEEP_ME", "preserved")
    env: dict[str, str] | None
    if explicit_env:
        env = {"KEEP_ME": "preserved", witness_key: witness}
    else:
        monkeypatch.setenv(witness_key, witness)
        env = None

    pu.spawn_daemon(
        ["/opt/svc/bin", "serve"],
        cwd=tmp_path,
        log_path=tmp_path / "d.log",
        env=env,
        breakaway=(os.name != "nt"),
    )

    (child_env,) = seen_envs
    assert child_env["KEEP_ME"] == "preserved"
    assert not any(k.upper() == "UPDATE_DRIVER_WITNESS" for k in child_env)
