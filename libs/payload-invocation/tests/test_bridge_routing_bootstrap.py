"""POSIX route inspection uses prepared Python without an incumbent dependency."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed,
)
from test_codespaces_installer_construction import _run

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.skipif(os.name == "nt", reason="requires POSIX Bash"),
]


def _program(seed: Seed) -> str:
    text = (seed.scripts / "install.sh").read_text(encoding="utf-8")
    functions = []
    for name in (
        "_bootstrap_python", "_route_python", "_active_port", "_active_host",
        "_active_is_forward", "_active_signature", "_pinned_base_url",
        "_update_lifecycle_still_targets_predecessor",
    ):
        body = text.split(f"{name}() {{", 1)[1].split("\n}\n", 1)[0]
        functions.append(f"{name}() {{{body}\n}}\n")
    return (
        "set -euo pipefail\n"
        f". {_quote(seed.scripts / 'installer-bootstrap.sh', 'bash')}\n"
        f"INSTALL_DIR={_quote(seed.root, 'bash')}\n"
        f"VENV_DIR={_quote(seed.root / 'candidate', 'bash')}\nPORT=9280\n"
        "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
        "_step() { :; }\n"
        '_rt_python() { printf called > "$AMBIENT_MARKER"; return 99; }\n'
        + "\n".join(functions)
    )


@pytest.mark.parametrize("shell", ("bash",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize(
    ("bind", "host", "forward"),
    [
        ("192.0.2.10", "192.0.2.10", False),
        ("2001:db8::1", "[2001:db8::1]", False),
        ("0.0.0.0", "127.0.0.1", False),
        ("::", "127.0.0.1", False),
        ("bridge.example.com", "bridge.example.com", False),
        ("bad/authority", "127.0.0.1", False),
        ("127.0.0.1", "127.0.0.1", True),
    ],
)
def test_bridge_prepared_route_readers(
    seed: Seed, shell: str, materialized: bool, bind: str, host: str,
    forward: bool, record_property: Callable[[str, object], None],
) -> None:
    active = {"bind": bind, "port": 41000, "pid": 123, "generation": 7}
    if forward:
        active["forwarded"] = True
    route = seed.root / "active.json"
    route.write_text(json.dumps({"active": active}), encoding="utf-8")
    before = route.read_bytes()
    candidate = seed.root / "candidate" / "bin"
    candidate.mkdir(parents=True)
    trap = candidate / "python"
    trap.write_text('#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 99\n')
    trap.chmod(0o700)
    program = _program(seed) + (
        'printf "PORT=%s\\n" "$(_active_port)"\n'
        'printf "HOST=%s\\n" "$(_active_host)"\n'
        'if _active_is_forward; then echo FORWARD=yes; else echo FORWARD=no; fi\n'
        'signature="$(_active_signature || true)"\n'
        'printf "SIGNATURE=%s\\n" "$signature"\n'
        'if [[ -n "$signature" ]]; then\n'
        '  printf "PINNED=%s\\n" "$(_pinned_base_url "$signature")"\n'
        '  _update_lifecycle_still_targets_predecessor "$signature"\n'
        '  if _update_lifecycle_still_targets_predecessor other; then exit 98; fi\n'
        'fi\n'
    )
    result = _run(seed, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    values = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert values["PORT"] == "41000"
    assert values["HOST"] == host
    assert values["FORWARD"] == ("yes" if forward else "no")
    if forward:
        assert values["SIGNATURE"] == ""
    else:
        assert json.loads(values["SIGNATURE"]) == active
        pinned_host = {"0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(bind, bind)
        if ":" in bind and bind != "::":
            pinned_host = f"[{bind}]"
        assert values["PINNED"] == f"http://{pinned_host}:41000"
    assert route.read_bytes() == before
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("bridge_routing_bootstrap", json.dumps({
        "materialized": materialized, "mode": bind, "ambient_calls": 0,
        "network": "disabled", "forward": forward,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", ("bash",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("preparation", ("missing", "non-executable", "directory"))
def test_bridge_route_missing_preparation_fails_closed(
    seed: Seed, shell: str, materialized: bool, preparation: str,
    record_property: Callable[[str, object], None],
) -> None:
    route = seed.root / "active.json"
    route.write_text('{"active":{"bind":"192.0.2.10","port":41000,"pid":123}}')
    before = route.read_bytes()
    invalid = seed.root.parent / "invalid-python"
    program = _program(seed)
    if preparation == "missing":
        invalid.mkdir()
        seed.env["UV_PYTHON_INSTALL_DIR"] = str(invalid)
    else:
        if preparation == "directory":
            invalid.mkdir()
        else:
            invalid.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            invalid.chmod(0o600)
        program += f"BRIDGE_BOOTSTRAP_PYTHON={_quote(invalid, shell)}\n"
    program += (
        "if _route_python; then exit 91; fi\n"
        "if _active_port; then exit 92; fi\n"
        '[[ "$(_active_host)" == 127.0.0.1 ]]\n'
        "_active_is_forward\n"
        "if _active_signature; then exit 93; fi\n"
        "if _pinned_base_url '{\"port\":41000}'; then exit 94; fi\n"
        'if _update_lifecycle_still_targets_predecessor ""; then exit 95; fi\n'
        "echo REFUSED\n"
    )
    result = _run(seed, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "REFUSED"
    assert result.stderr
    assert route.read_bytes() == before
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    assert not (seed.root / "candidate").exists()
    record_property("bridge_routing_bootstrap", json.dumps({
        "materialized": materialized, "mode": preparation,
        "ambient_calls": 0, "network": "disabled", "forward": True,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", ("bash",))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize(
    ("content", "port", "forward"),
    [
        (None, "", False),
        ("{", "", False),
        ('{"active":{"port":0}}', "", False),
        ('{"active":{"port":41000}}', "41000", True),
    ],
    ids=("absent", "malformed", "invalid-port", "legacy-forward"),
)
def test_bridge_route_fallbacks(
    seed: Seed, shell: str, materialized: bool, content: str | None,
    port: str, forward: bool, record_property: Callable[[str, object], None],
) -> None:
    route = seed.root / "active.json"
    if content is not None:
        route.write_text(content, encoding="utf-8")
    result = _run(seed, shell, _program(seed) + (
        'printf "PORT=%s\\n" "$(_active_port || true)"\n'
        'printf "HOST=%s\\n" "$(_active_host)"\n'
        'if _active_is_forward; then echo FORWARD=yes; else echo FORWARD=no; fi\n'
        'if _active_signature; then exit 96; fi\n'
        'printf "PINNED=%s\\n" "$(_pinned_base_url "")"\n'
    ))
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == {
        "PORT": port, "HOST": "127.0.0.1",
        "FORWARD": "yes" if forward else "no", "PINNED": "http://127.0.0.1:9280",
    }
    assert (route.read_text() if route.exists() else None) == content
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("bridge_routing_bootstrap", json.dumps({
        "materialized": materialized, "mode": content, "ambient_calls": 0,
        "network": "disabled", "forward": forward,
    }, sort_keys=True))
