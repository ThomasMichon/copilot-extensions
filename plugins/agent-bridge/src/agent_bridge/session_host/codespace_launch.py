"""Session-owned settings applied after CodeSpace provider preparation."""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import wraps
from typing import Any, Protocol, TypeVar, cast

log = logging.getLogger("agent-bridge.session-host.codespace")

# Only this static program and an opaque token cross the command/log boundary.
ENVIRONMENT_PROGRAM = """import json,os,pathlib,stat,sys
action,token=sys.argv[1:3]
if len(token)!=32 or any(c not in '0123456789abcdef' for c in token):
    raise SystemExit('Invalid child environment reference')
directory=pathlib.Path.home()/('.agent-bridge-child-env-'+token)
path=directory/'environment.json'
def private(info,kind,mode):
    if not kind(info.st_mode) or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=mode:
        raise ValueError('Unsafe child environment storage')
def check_directory():
    private(directory.lstat(),stat.S_ISDIR,0o700)
try:
    if action=='write':
        directory.mkdir(mode=0o700)
        check_directory()
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'wb') as stream:
            stream.write(sys.stdin.buffer.read())
    elif action=='cleanup':
        try:
            check_directory()
        except FileNotFoundError:
            pass
        else:
            path.unlink(missing_ok=True)
            directory.rmdir()
    elif action=='consume':
        check_directory()
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'r',encoding='utf-8') as stream:
            private(os.fstat(stream.fileno()),stat.S_ISREG,0o600)
            path.unlink()
            directory.rmdir()
            values=json.load(stream)
        if not isinstance(values,dict) or any(
            not isinstance(k,str) or not k or '=' in k or '\\0' in k
            or not isinstance(v,str) or '\\0' in v for k,v in values.items()
        ):
            raise ValueError('Invalid child environment')
        environment=dict(os.environ)
        environment.update(values)
        os.execvpe(sys.argv[3],sys.argv[3:],environment)
    else:
        raise ValueError('Invalid child environment operation')
except Exception:
    raise SystemExit('CodeSpace child environment operation failed') from None
"""


class EnvironmentTransport(Protocol):
    """Existing private stdin channel; command text may be logged."""

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]: ...


async def _settle(operation: Awaitable[tuple[int, str, str]]) -> tuple[int, str, str]:
    task = asyncio.ensure_future(operation)
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = exc
    result = task.result()
    if cancellation is not None:
        raise cancellation
    return result


class PrivateChildEnvironment:
    """Hold one launch's private payload until its child consumes it or cleanup."""

    def __init__(self, transport: EnvironmentTransport, environment: Mapping[str, str]) -> None:
        self.transport = transport
        self.environment = dict(environment)
        self.token = uuid.uuid4().hex
        self.started = False
        self.written = False

    def _command(self, action: str) -> str:
        return shlex.join(["python3", "-I", "-S", "-c", ENVIRONMENT_PROGRAM, action, self.token])

    async def prepare(self, child: list[str]) -> list[str]:
        for key, value in self.environment.items():
            if not isinstance(key, str) or not key or "=" in key or "\0" in key or not isinstance(value, str) or "\0" in value:
                raise ValueError("Invalid CodeSpace child environment")
        if not self.written:
            self.started = True
            try:
                rc, _out, _err = await _settle(self.transport.run(
                    self._command("write"), timeout=30.0,
                    input_bytes=json.dumps(self.environment).encode("utf-8"),
                ))
            except Exception:
                raise RuntimeError("Could not stage private CodeSpace child environment") from None
            if rc:
                raise RuntimeError("Could not stage private CodeSpace child environment")
            self.written = True
        return ["python3", "-I", "-S", "-c", ENVIRONMENT_PROGRAM, "consume", self.token, *child]

    async def cleanup(self) -> None:
        if not self.started:
            return
        try:
            rc, _out, _err = await _settle(self.transport.run(self._command("cleanup"), timeout=30.0))
            if rc:
                log.warning("CodeSpace child environment cleanup is unconfirmed")
        except Exception:
            log.warning("CodeSpace child environment cleanup is unconfirmed")


F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def with_private_child_settings(function: F) -> F:
    """Keep payload custody through the existing complete Host/ACP connection."""
    @wraps(function)
    async def wrapped(manager: Any, target: Any, **kwargs: Any) -> Any:
        spawner = kwargs.get("spawner")
        prepare = getattr(spawner, "prepare_child", None)
        if spawner is None or getattr(spawner, "boundary", None) != "codespace" or prepare is None:
            return await function(manager, target, **kwargs)
        arguments = tuple(target.copilot_args)
        owner = PrivateChildEnvironment(
            spawner.transport, {**target.env, "AGENT_BRIDGE_SESSION_ID": kwargs["session_id"]},
        )

        async def prepare_private_child(argv: list[str]) -> list[str]:
            prepared = await prepare(argv)
            return await owner.prepare(apply_child_settings(prepared, arguments))

        spawner.prepare_child = prepare_private_child
        try:
            return await function(manager, target, **kwargs)
        finally:
            try:
                await owner.cleanup()
            finally:
                spawner.prepare_child = prepare

    return cast(F, wrapped)


def apply_child_settings(
    prepared: list[str], copilot_args: Sequence[str],
) -> list[str]:
    """Keep session settings on the final child, outside shared provider metadata."""
    if len(prepared) != 3 or prepared[:2] != ["bash", "-lc"]:
        raise ValueError("CodeSpace preparation did not return its child login shell")
    command = prepared[2]
    if copilot_args:
        command += " " + shlex.join(copilot_args)
    return ["bash", "-lc", command]
