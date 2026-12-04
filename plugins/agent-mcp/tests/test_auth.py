from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time

import pytest

from agent_mcp.auth import (
    CommandInjector,
    EntraInjector,
    EnvInjector,
    GitCredentialInjector,
    NoneInjector,
    build_injector,
    parse_response,
)
from agent_mcp.auth.base import TokenInjector
from agent_mcp.config import AuthSpec, CacheSpec, parse_config


def _cfg(auth, server=None):
    doc = {"server": server or {"type": "http", "url": "https://mcp.example/o"}, "auth": auth}
    return parse_config(doc)


def test_parse_response_keyvalue():
    fields = parse_response("protocol=https\nhost=h\ntoken=abc\n\n")
    assert fields["token"] == "abc"
    assert fields["host"] == "h"


def test_parse_response_empty():
    assert parse_response(None) == {}
    assert parse_response("") == {}


def test_build_none():
    inj = build_injector(_cfg({"kind": "none"}))
    assert isinstance(inj, NoneInjector)


async def test_none_injects_nothing():
    inj = NoneInjector()
    assert await inj.headers() == {}
    assert await inj.child_env() == {}


async def test_env_injector_header(monkeypatch):
    monkeypatch.setenv("MY_TOK", "s3cret")
    inj = build_injector(_cfg({"kind": "env", "source_env": "MY_TOK"}))
    assert isinstance(inj, EnvInjector)
    assert await inj.headers() == {"Authorization": "Bearer s3cret"}


async def test_env_injector_static_value_and_child_env():
    inj = build_injector(_cfg(
        {"kind": "static", "value": "lit", "target_env": "API_KEY", "format": "{token}"},
        server={"type": "stdio", "command": "npx"},
    ))
    assert await inj.headers() == {"Authorization": "lit"}
    assert await inj.child_env() == {"API_KEY": "lit"}


async def test_env_injector_missing_token_is_empty():
    inj = build_injector(_cfg({"kind": "env", "source_env": "DEFINITELY_UNSET_VAR_XYZ"}))
    assert await inj.headers() == {}


async def test_token_injector_caches_and_invalidates(monkeypatch):
    calls = {"n": 0}

    monkeypatch.setenv("ROT", "v1")
    inj = build_injector(_cfg({"kind": "env", "source_env": "ROT"}))

    orig = inj._acquire

    async def counting():
        calls["n"] += 1
        return await orig()

    inj._acquire = counting
    await inj.headers()
    await inj.headers()
    assert calls["n"] == 1  # cached
    await inj.invalidate()
    await inj.headers()
    assert calls["n"] == 2


async def test_entra_injector_wraps_source(monkeypatch):
    monkeypatch.setattr("agent_mcp.auth.injectors.shutil.which", lambda name: None)
    inj = build_injector(_cfg({"kind": "entra", "resource": "res"}))
    assert isinstance(inj, EntraInjector)

    class FakeSource:
        async def resolve(self, action, fields, *, timeout=30.0):
            assert action == "get-azure-token"
            assert fields["resource"] == "res"
            return "protocol=https\nhost=h\ntoken=AZTOKEN\n\n"

    inj._source = FakeSource()
    assert await inj.headers() == {"Authorization": "Bearer AZTOKEN"}


class _FakeProc:
    def __init__(self, stdout: bytes, stderr: bytes, returncode: int) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode

    async def communicate(self, input=None):
        return self._stdout, self._stderr


class _ExplodingSource:
    """A fake ``az_login`` source that fails the test if it's ever reached."""

    async def resolve(self, *args, **kwargs):
        raise AssertionError("should not fall back to the local az CLI here")


async def test_entra_injector_prefers_relay_helper_on_path(monkeypatch):
    monkeypatch.setattr(
        "agent_mcp.auth.injectors.shutil.which",
        lambda name: "/fake/ado-auth-helper" if name == "ado-auth-helper" else None,
    )
    captured = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        return _FakeProc(b"HELPERTOKEN\n", b"", 0)

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_cfg({
        "kind": "entra", "resource": "499b84ac-1321-427f-aa17-267ca6975798",
    }))
    inj._source = _ExplodingSource()

    assert await inj.acquire_secret() == "HELPERTOKEN"
    assert captured["argv"] == (
        "/fake/ado-auth-helper", "get-access-token", "--scope",
        "499b84ac-1321-427f-aa17-267ca6975798/.default",
    )


async def test_entra_injector_skips_helper_when_tenant_configured(monkeypatch):
    def which(name):
        raise AssertionError("should not probe PATH when a tenant is configured")

    monkeypatch.setattr("agent_mcp.auth.injectors.shutil.which", which)

    inj = build_injector(_cfg({
        "kind": "entra", "resource": "res", "tenant": "contoso.onmicrosoft.com",
    }))

    class FakeSource:
        async def resolve(self, action, fields, *, timeout=30.0):
            assert fields["tenant"] == "contoso.onmicrosoft.com"
            return "protocol=https\nhost=h\ntoken=AZTOKEN\n\n"

    inj._source = FakeSource()
    assert await inj.acquire_secret() == "AZTOKEN"


async def test_entra_injector_falls_back_when_helper_returns_no_token(monkeypatch):
    monkeypatch.setattr(
        "agent_mcp.auth.injectors.shutil.which",
        lambda name: "/fake/ado-auth-helper" if name == "ado-auth-helper" else None,
    )

    async def fake_exec(*argv, **kwargs):
        return _FakeProc(b"", b"relay unreachable\n", 1)

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_cfg({"kind": "entra", "resource": "res"}))

    class FakeSource:
        async def resolve(self, action, fields, *, timeout=30.0):
            return "protocol=https\nhost=h\ntoken=FALLBACK\n\n"

    inj._source = FakeSource()
    assert await inj.acquire_secret() == "FALLBACK"


async def test_entra_injector_logs_stderr_on_silent_denial(monkeypatch, caplog):
    """A clean exit with an empty token (the shape of a silent relay denial --
    e.g. a resource outside the Codespace's az-login allowlist) must surface
    whatever diagnostic the helper *did* emit, not swallow it silently."""
    monkeypatch.setattr(
        "agent_mcp.auth.injectors.shutil.which",
        lambda name: "/fake/ado-auth-helper" if name == "ado-auth-helper" else None,
    )

    async def fake_exec(*argv, **kwargs):
        return _FakeProc(
            b"", b"ado-auth-helper-relay: get-azure-token denied for scope='...'\n", 0,
        )

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_cfg({"kind": "entra", "resource": "res"}))

    class FakeSource:
        async def resolve(self, action, fields, *, timeout=30.0):
            return "protocol=https\nhost=h\ntoken=FALLBACK\n\n"

    inj._source = FakeSource()
    with caplog.at_level("WARNING", logger="agent-mcp.auth"):
        assert await inj.acquire_secret() == "FALLBACK"
    assert any("get-azure-token denied" in rec.message for rec in caplog.records)


class _HangingProc:
    """A fake process whose ``communicate()`` never returns on its own."""

    def __init__(self) -> None:
        self.pid = 999_999_999  # not a real PID -- exercises the fallback path
        self.returncode: int | None = None
        self.killed = False
        self.waited = False

    async def communicate(self):
        await asyncio.sleep(10)
        return b"", b""  # pragma: no cover -- cancelled by wait_for before this

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waited = True
        return self.returncode


async def test_entra_injector_reaps_hung_helper_on_timeout(monkeypatch):
    proc = _HangingProc()
    monkeypatch.setattr(
        "agent_mcp.auth.injectors.shutil.which",
        lambda name: "/fake/ado-auth-helper" if name == "ado-auth-helper" else None,
    )

    async def fake_exec(*argv, **kwargs):
        return proc

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_cfg({"kind": "entra", "resource": "res"}))
    inj._timeout = 0.05

    class FakeSource:
        async def resolve(self, action, fields, *, timeout=30.0):
            return "protocol=https\nhost=h\ntoken=FALLBACK\n\n"

    inj._source = FakeSource()

    assert await inj.acquire_secret() == "FALLBACK"
    assert proc.killed
    assert proc.waited


async def test_terminate_tree_kills_a_real_process():
    # Beyond the fake-process test above (which forces the fallback path via an
    # invalid PID): prove _terminate_tree actually terminates a genuine, running
    # child through the real killpg/taskkill path, not just a mocked one.
    from agent_procutil import windowless_daemon_kwargs

    from agent_mcp.auth.injectors import _terminate_tree

    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        **windowless_daemon_kwargs(),
    )
    assert proc.returncode is None  # still running

    await _terminate_tree(proc)

    assert proc.returncode is not None  # the OS confirmed it's actually gone


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group teardown path")
async def test_terminate_tree_kills_real_descendant_posix(tmp_path):
    """_terminate_tree must kill a spawned DESCENDANT, not just the direct child."""
    from agent_mcp.auth.injectors import _terminate_tree

    marker = tmp_path / "gpid"
    code = (
        "import subprocess,time;"
        "p=subprocess.Popen(['sleep','30']);"
        f"open({str(marker)!r},'w').write(str(p.pid));"
        "time.sleep(30)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, start_new_session=True,
    )

    gpid = None
    for _ in range(50):
        if marker.exists() and marker.read_text().strip():
            gpid = int(marker.read_text().strip())
            break
        await asyncio.sleep(0.1)
    assert gpid is not None, "descendant never started"
    assert _alive(gpid)

    await _terminate_tree(proc)
    assert proc.returncode is not None

    deadline = time.time() + 5
    while time.time() < deadline and _alive(gpid):
        await asyncio.sleep(0.1)
    assert not _alive(gpid), "descendant survived the tree-kill"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group teardown path")
async def test_terminate_tree_does_not_kill_a_foreign_shared_group(tmp_path):
    """A child sharing OUR own process group (no ``start_new_session`` -- the
    ``COPILOT_EXTENSIONS_TEST_CONTAINED=1`` case) must still be killed directly,
    but ``_terminate_tree`` must NOT ``killpg`` that shared group, or it would
    take down an unrelated sibling/the caller's own group along with it.
    """
    from agent_mcp.auth.injectors import _terminate_tree

    sibling = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)",
    )
    target = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)",
    )
    try:
        assert os.getpgid(target.pid) == os.getpgid(0)  # shares our group

        await _terminate_tree(target)
        assert target.returncode is not None  # still killed, just not via killpg

        await asyncio.sleep(0.3)
        assert _alive(sibling.pid), "a shared-group sibling was killed by killpg"
    finally:
        with contextlib.suppress(ProcessLookupError):
            sibling.kill()
        await sibling.wait()


def test_build_git_credential_derives_host():
    inj = build_injector(_cfg(
        {"kind": "git-credential"},
        server={"type": "http", "url": "https://dev.azure.com/org"},
    ))
    assert isinstance(inj, GitCredentialInjector)
    assert inj._host == "dev.azure.com"


# -- command injector -------------------------------------------------------

def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _command_cfg(auth_over, *, stdio=True):
    auth = {"kind": "command"}
    auth.update(auth_over)
    server = {"type": "stdio", "command": "npx"} if stdio else \
        {"type": "http", "url": "https://mcp.example/o"}
    return _cfg(auth, server=server)


def test_build_command_injector():
    inj = build_injector(_command_cfg({"command": "vault"}))
    assert isinstance(inj, CommandInjector)


async def test_command_raw_mode_child_env():
    inj = build_injector(_command_cfg({
        "command": _py("import sys; sys.stdout.write('rawtok\\n')"),
        "parse": "raw",
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "rawtok"}


async def test_command_keyvalue_default_token():
    inj = build_injector(_command_cfg({
        "command": _py("print('password=pw123')"),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "pw123"}


async def test_command_keyvalue_field_selects_key():
    inj = build_injector(_command_cfg({
        "command": _py("print('token=t'); print('password=p')"),
        "field": "password",
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "p"}


async def test_command_header_injection():
    inj = build_injector(_command_cfg(
        {"command": _py("print('password=h3y')"), "parse": "keyvalue"},
        stdio=False,
    ))
    assert await inj.headers() == {"Authorization": "Bearer h3y"}


async def test_command_receives_request_on_stdin():
    # Echo back the host field from the git-credential request as the token.
    code = (
        "import sys\n"
        "f=dict(l.split('=',1) for l in sys.stdin.read().splitlines() if '=' in l)\n"
        "print('password=' + f.get('host',''))"
    )
    inj = build_injector(_command_cfg({
        "command": _py(code),
        "request": {"protocol": "https", "host": "vault.example"},
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "vault.example"}


async def test_command_nonzero_exit_is_empty():
    inj = build_injector(_command_cfg({
        "command": _py("import sys; sys.exit(3)"),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {}


async def test_command_failure_records_reason_without_stderr():
    inj = build_injector(_command_cfg({
        "command": _py("import sys; sys.stderr.write('do-not-leak'); sys.exit(3)"),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {}
    assert inj.last_failure.startswith("auth command failed (exit 3): ")
    assert "do-not-leak" not in inj.last_failure


async def test_failed_acquisition_is_negatively_cached_until_invalidate():
    inj = build_injector(_command_cfg({"command": _py("import sys; sys.exit(3)")}))
    calls = {"n": 0}

    async def failing():
        calls["n"] += 1
        inj.last_failure = "boom"
        return None

    inj._acquire = failing
    assert await inj.headers() == {}
    assert await inj.headers() == {}
    assert calls["n"] == 1  # recent failure: source not re-run per request
    await inj.invalidate()  # e.g. a 401 retry or an explicit refresh
    assert await inj.headers() == {}
    assert calls["n"] == 2


async def test_empty_token_is_not_cached_as_success(monkeypatch):
    import agent_mcp.auth.base as auth_base

    inj = build_injector(_command_cfg({"command": _py("import sys; sys.exit(3)")}))
    calls = {"n": 0}

    async def empty():
        calls["n"] += 1
        return ""

    inj._acquire = empty
    assert await inj.headers() == {}
    monkeypatch.setattr(auth_base, "NEGATIVE_CACHE_SECONDS", 0.0)
    assert await inj.headers() == {}
    assert calls["n"] == 2  # retried after the negative window, not stuck on ""


async def test_negative_cache_skipped_when_caching_disabled():
    inj = build_injector(_command_cfg({
        "command": _py("import sys; sys.exit(3)"), "cache": {"scope": "none"},
    }))
    calls = {"n": 0}

    async def failing():
        calls["n"] += 1
        return None

    inj._acquire = failing
    await inj.headers()
    await inj.headers()
    assert calls["n"] == 2
    assert inj.last_failure == "'command' credential source returned no token"


async def test_success_after_failure_clears_reason(monkeypatch):
    monkeypatch.delenv("FLAKY_TOK", raising=False)
    inj = build_injector(_cfg({"kind": "env", "source_env": "FLAKY_TOK"}))
    assert await inj.headers() == {}
    assert inj.last_failure == "environment variable FLAKY_TOK is not set"
    monkeypatch.setenv("FLAKY_TOK", "ok")
    await inj.invalidate()
    assert await inj.headers() == {"Authorization": "Bearer ok"}
    assert inj.last_failure is None


async def test_command_not_found_is_empty():
    inj = build_injector(_command_cfg({
        "command": ["definitely-not-a-real-cmd-xyz"],
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {}


async def test_command_timeout_kills_child(monkeypatch):
    # A command that outlives the timeout must be reaped, not leaked.
    inj = build_injector(_command_cfg({
        "command": [sys.executable, "-c", "import time; time.sleep(30)"],
        "target_env": "API_KEY",
    }))
    inj._timeout = 0.5
    captured: dict = {}

    from agent_mcp.auth import injectors as injectors_module
    orig_term = injectors_module._terminate_proc

    async def spy(proc):
        captured["proc"] = proc
        await orig_term(proc)

    monkeypatch.setattr("agent_mcp.auth.injectors._terminate_proc", spy)
    assert await inj.child_env() == {}  # timed out -> no token
    proc = captured.get("proc")
    assert proc is not None
    assert proc.returncode is not None  # reaped (not left running)


async def test_command_source_env_first(monkeypatch):
    monkeypatch.setenv("PRESET_TOK", "from-env")
    inj = build_injector(_command_cfg({
        "command": _py("print('password=from-cmd')"),
        "source_env": "PRESET_TOK",
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "from-env"}  # env wins; cmd not run


async def test_command_source_env_absent_runs_command(monkeypatch):
    monkeypatch.delenv("PRESET_TOK_ABSENT", raising=False)
    inj = build_injector(_command_cfg({
        "command": _py("print('password=from-cmd')"),
        "source_env": "PRESET_TOK_ABSENT",
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "from-cmd"}


async def test_command_caches_until_invalidate():
    inj = build_injector(_command_cfg({
        "command": _py("print('password=cached')"),
        "target_env": "API_KEY",
    }))
    calls = {"n": 0}
    orig = inj._acquire

    async def counting():
        calls["n"] += 1
        return await orig()

    inj._acquire = counting
    await inj.child_env()
    await inj.child_env()
    assert calls["n"] == 1
    await inj.invalidate()
    await inj.child_env()
    assert calls["n"] == 2


# -- command self-heal (auth.repair) ----------------------------------------


def _marker_mint(marker) -> list[str]:
    # Hard-fails (exit 7) until `marker` exists; then prints a token.
    return _py(
        "import os, sys\n"
        f"m = r'{marker}'\n"
        "print('password=healed') if os.path.exists(m) else sys.exit(7)\n"
    )


def _touch_repair(marker) -> list[str]:
    return _py(f"import pathlib; pathlib.Path(r'{marker}').write_text('x')")


def test_parse_auth_repair_command():
    cfg = _cfg({"kind": "command", "command": ["mint"], "repair": ["fix", "--force"]})
    assert cfg.auths[0].repair == ["fix", "--force"]
    # a bare string repair is accepted too
    assert _cfg({"kind": "command", "command": ["m"], "repair": "fixit"}
                ).auths[0].repair == ["fixit"]


def test_parse_auth_repair_defaults_empty():
    assert _cfg({"kind": "command", "command": ["m"]}).auths[0].repair == []


async def test_command_repair_heals_then_retry_succeeds(tmp_path):
    marker = tmp_path / "healed"
    inj = build_injector(_command_cfg({
        "command": _marker_mint(marker),
        "repair": _touch_repair(marker),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "healed"}
    assert marker.exists()  # repair ran and unblocked the retry


async def test_command_repair_that_fails_yields_no_token(tmp_path):
    inj = build_injector(_command_cfg({
        "command": _py("import sys; sys.exit(7)"),
        "repair": _py("import sys; sys.exit(1)"),  # repair itself fails
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {}  # no token, and no loop


async def test_command_repair_runs_once_and_retries_once(tmp_path):
    calls = tmp_path / "calls"
    rcalls = tmp_path / "rcalls"
    mint = _py(
        f"import pathlib, sys; p = pathlib.Path(r'{calls}'); "
        "p.write_text((p.read_text() if p.exists() else '') + 'x'); sys.exit(7)"
    )
    repair = _py(
        f"import pathlib; p = pathlib.Path(r'{rcalls}'); "
        "p.write_text((p.read_text() if p.exists() else '') + 'r')"
    )
    inj = build_injector(_command_cfg({
        "command": mint, "repair": repair, "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {}
    assert calls.read_text() == "xx"  # mint ran exactly twice (initial + one retry)
    assert rcalls.read_text() == "r"  # repair ran exactly once -- never a loop


async def test_command_success_skips_repair(tmp_path):
    rcalls = tmp_path / "rcalls"
    inj = build_injector(_command_cfg({
        "command": _py("print('password=ok')"),
        "repair": _py(f"import pathlib; pathlib.Path(r'{rcalls}').write_text('r')"),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "ok"}
    assert not rcalls.exists()  # repair never runs when the mint succeeds


# -- Windows no-window creationflags on the mint/repair spawns ---------------

async def test_command_mint_passes_windowless_daemon_kwargs(monkeypatch):
    # The mint spawn must carry whatever agent_procutil.
    # windowless_daemon_kwargs() returns (copilot-extensions#5425; tree-reap
    # follow-up) -- captured via the same fake_exec monkeypatch pattern used
    # for EntraInjector above. Stub the helper to a sentinel rather than
    # asserting a specific key, since its shape legitimately differs by
    # platform (`creationflags` on Windows, `start_new_session` on POSIX).
    sentinel = {"sentinel-no-window-flag": True}
    monkeypatch.setattr("agent_mcp.auth.injectors.windowless_daemon_kwargs", lambda: sentinel)

    captured: dict = {}

    async def fake_exec(*argv, **kwargs):
        captured["kwargs"] = kwargs
        return _FakeProc(b"token=abc\n", b"", 0)

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_command_cfg({
        "command": _py("print('token=abc')"),
        "target_env": "API_KEY",
    }))
    assert await inj.child_env() == {"API_KEY": "abc"}
    assert captured["kwargs"]["sentinel-no-window-flag"] is True


async def test_command_repair_passes_windowless_daemon_kwargs(monkeypatch):
    # Same requirement on the separate `auth.repair` spawn path.
    sentinel = {"sentinel-no-window-flag": True}
    monkeypatch.setattr("agent_mcp.auth.injectors.windowless_daemon_kwargs", lambda: sentinel)

    captured: list[dict] = []

    async def fake_exec(*argv, **kwargs):
        captured.append(kwargs)
        if argv and argv[0] == "definitely-not-a-real-cmd-xyz":
            raise FileNotFoundError(argv[0])  # mint hard-fails -> triggers repair
        return _FakeProc(b"", b"", 0)

    monkeypatch.setattr("agent_mcp.auth.injectors.asyncio.create_subprocess_exec", fake_exec)

    inj = build_injector(_command_cfg({
        "command": ["definitely-not-a-real-cmd-xyz"],
        "repair": ["definitely-fine"],
        "target_env": "API_KEY",
    }))
    await inj.child_env()
    # The mint attempt(s) raise before create_subprocess_exec returns, but the
    # call itself is still captured; the repair spawn is the other argv.
    assert len(captured) >= 2
    assert all(kw.get("sentinel-no-window-flag") is True for kw in captured)


# -- composite (multi-secret) injector --------------------------------------
def _multi_cfg(specs):
    return _cfg(specs, server={"type": "stdio", "command": "npx"})


async def test_composite_merges_two_command_secrets():
    from agent_mcp.auth import CompositeInjector
    inj = build_injector(_multi_cfg([
        {"kind": "command", "command": _py("print('password=pw1')"),
         "parse": "keyvalue", "target_env": "PASSWORD_VAR"},
        {"kind": "command", "command": _py("import sys; sys.stdout.write('rawkey\\n')"),
         "parse": "raw", "target_env": "KEY_VAR"},
    ]))
    assert isinstance(inj, CompositeInjector)
    assert await inj.child_env() == {"PASSWORD_VAR": "pw1", "KEY_VAR": "rawkey"}


async def test_composite_invalidate_fans_out():
    inj = build_injector(_multi_cfg([
        {"kind": "command", "command": _py("print('password=a')"),
         "parse": "keyvalue", "target_env": "A"},
        {"kind": "command", "command": _py("print('password=b')"),
         "parse": "keyvalue", "target_env": "B"},
    ]))
    counts = {"a": 0, "b": 0}
    for sub, key in zip(inj.injectors, ("a", "b"), strict=True):
        orig = sub._acquire

        def make(o, k):
            async def c():
                counts[k] += 1
                return await o()
            return c
        sub._acquire = make(orig, key)
    await inj.child_env()
    await inj.child_env()
    assert counts == {"a": 1, "b": 1}  # both cached
    await inj.invalidate()
    await inj.child_env()
    assert counts == {"a": 2, "b": 2}  # both refreshed


# --- shared / on-disk token caching (auth.cache) ---------------------------

def _jwt(exp: int) -> str:
    import base64
    import json

    p = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
    return "h." + p + ".s"


class _Counter(TokenInjector):
    """A TokenInjector whose _acquire returns a fixed token and counts calls."""

    name = "counter"

    def __init__(self, spec: AuthSpec, token: str) -> None:
        super().__init__(spec)
        self._token = token
        self.calls = 0

    async def _acquire(self) -> str | None:
        self.calls += 1
        return self._token


def _shared_spec() -> AuthSpec:
    return AuthSpec(kind="command", command=["mint", "R"], resource="R",
                    cache=CacheSpec(scope="shared"))


def test_parse_auth_cache_policy():
    cfg = _cfg({"kind": "command", "command": ["x"],
                "cache": {"scope": "shared", "ttl": "3600", "skew": 30}})
    c = cfg.auths[0].cache
    assert (c.scope, c.ttl, c.skew) == ("shared", "3600", 30)


def test_parse_auth_cache_default_and_shorthand():
    assert _cfg({"kind": "none"}).auths[0].cache.scope == "memory"
    assert _cfg({"kind": "command", "command": ["x"], "cache": "shared"}
                ).auths[0].cache.scope == "shared"


def test_parse_auth_cache_bad_scope():
    import pytest

    from agent_mcp.config import ConfigError

    with pytest.raises(ConfigError):
        _cfg({"kind": "command", "command": ["x"], "cache": {"scope": "bogus"}})


def test_parse_auth_cache_bad_ttl_and_skew():
    import pytest

    from agent_mcp.config import ConfigError

    for bad in ("nan", "inf", "-5", "0", "garbage"):
        with pytest.raises(ConfigError):
            _cfg({"kind": "command", "command": ["x"], "cache": {"ttl": bad}})
    with pytest.raises(ConfigError):
        _cfg({"kind": "command", "command": ["x"], "cache": {"skew": -1}})
    # a positive numeric ttl is accepted verbatim
    assert _cfg({"kind": "command", "command": ["x"], "cache": {"ttl": "3600"}}
                ).auths[0].cache.ttl == "3600"


async def test_shared_cache_persists_across_instances(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    import time

    tok = _jwt(int(time.time()) + 3600)
    a = _Counter(_shared_spec(), tok)
    assert await a.acquire_secret() == tok
    assert a.calls == 1
    b = _Counter(_shared_spec(), tok)  # simulate a fresh process
    assert await b.acquire_secret() == tok
    assert b.calls == 0  # served from the shared on-disk cache


async def test_shared_cache_invalidate_forces_reacquire(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    import time

    tok = _jwt(int(time.time()) + 3600)
    a = _Counter(_shared_spec(), tok)
    await a.acquire_secret()
    await a.invalidate()
    b = _Counter(_shared_spec(), tok)
    assert await b.acquire_secret() == tok
    assert b.calls == 1  # disk entry invalidated -> re-acquired


async def test_memory_scope_is_in_process_only(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    spec = AuthSpec(kind="command", command=["m"], cache=CacheSpec(scope="memory"))
    a = _Counter(spec, "opaque")
    assert await a.acquire_secret() == "opaque"
    assert await a.acquire_secret() == "opaque"
    assert a.calls == 1  # in-process memoization
    b = _Counter(spec, "opaque")
    await b.acquire_secret()
    assert b.calls == 1  # no shared disk state -> b re-acquires


async def test_none_scope_never_caches(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    spec = AuthSpec(kind="command", command=["m"], cache=CacheSpec(scope="none"))
    a = _Counter(spec, "tok")
    await a.acquire_secret()
    await a.acquire_secret()
    assert a.calls == 2  # no caching at all


