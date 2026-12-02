"""The portable closure must survive ordinary payload materialization."""

import importlib.util
import io
import json
from pathlib import Path
import posixpath
import re
import shutil
import sys
import time
from types import ModuleType
from typing import Any
import zipfile

import pytest

from agent_bridge import receiving_bundle


def _materializer() -> ModuleType:
    tools = Path(__file__).resolve().parents[3] / "tools"
    sys.path.insert(0, str(tools))
    try:
        spec = importlib.util.spec_from_file_location("materialize_receiving_assets", tools / "materialize_launch_wrapper_assets.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(tools))


def test_all_extension_entrypoints_preserve_mixed_sdk_loader_compatibility() -> None:
    from agent_procutil.owned_process import run_caller_owned

    node = shutil.which("node")
    assert node, "the extension SDK namespace control requires Node"
    root = Path(__file__).resolve().parents[3]
    fixture = Path(__file__).parent / "fixtures" / "extension-sdk-namespace.mjs"
    result = run_caller_owned(
        [node, "--experimental-vm-modules", str(fixture), str(root)],
        timeout=15, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    assert "Microsoft/GitHub SDK compatibility" in result.stdout


def test_built_mux_extensions_link_without_registering_a_session(tmp_path: Path) -> None:
    from agent_procutil.owned_process import run_caller_owned

    node = shutil.which("node")
    assert node, "portable extension linking requires Node"
    payload, _ = receiving_bundle.build_mux_support()
    target = tmp_path / "portable"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        archive.extractall(target)
    fixture = Path(__file__).parent / "fixtures" / "extension-sdk-namespace.mjs"
    result = run_caller_owned(
        [node, "--experimental-vm-modules", str(fixture), str(target), "portable"],
        timeout=15, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    assert "Microsoft/GitHub SDK compatibility" in result.stdout


def test_selected_extensions_and_canonical_pane_shell_survive_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[3]
    bridge = root / "plugins" / "agent-bridge"
    source_bytes, source_identity = receiving_bundle.build_mux_support()
    dest = tmp_path / "bridge"
    dest.mkdir()
    report = _materializer().materialize_into(
        source_consumer_dir=bridge, dest_consumer_dir=dest, canonical_root=root,
    )
    assert report and all(line.startswith("OK ") for line in report), report
    package = dest / "src" / "agent_bridge"
    monkeypatch.setattr(receiving_bundle, "_package_root", lambda: package)
    released_bytes, released_identity = receiving_bundle.build_mux_support()
    assert (released_bytes, released_identity) == (source_bytes, source_identity)
    with zipfile.ZipFile(io.BytesIO(released_bytes)) as archive:
        for name in archive.namelist():
            if name.endswith(".mjs"):
                source = archive.read(name).decode("utf-8")
                for match in re.finditer(r"""(?:\bfrom\s+|\bimport\s*(?:\(\s*)?)["'](\.[^"']+)["']""", source):
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), match.group(1)))
                    assert target in archive.namelist(), f"{name} imports missing asset {target}"
        assert archive.read("mux/pane-wrapper.sh") == (root / "worktree-manager/bin/pane-wrapper.sh").read_bytes()
        assets_root = "src/agent_bridge/receiving_assets/"
        originals: dict[str, Path] = {}
        for group in json.loads((bridge / "packaged-assets.json").read_text(encoding="utf-8"))["groups"]:
            payload_dir = group["payloadDir"].rstrip("/") + "/"
            if payload_dir.startswith(assets_root):
                for file in group["files"]:
                    originals[payload_dir.removeprefix(assets_root) + file] = root / group["canonicalDir"] / file
        for name in archive.namelist():
            if name.startswith("plugins/agent-remote-driver/"):
                assert name in originals, f"{name} has no declared canonical source"
                assert archive.read(name) == originals[name].read_bytes(), name
        metadata = json.loads(archive.read("plugins/agent-bridge/plugin.json"))
        assert metadata["name"] == "agent-bridge"
        assert not {"hooks", "sessionContext", "skills", "installerReadiness"} & metadata.keys()
        prerequisite = "plugins/agent-worktrees/src/agent_worktrees/mux_prerequisite.py"
        assert archive.read(prerequisite) == (root / prerequisite).read_bytes()
        assert not any(
            ("/src/" in name or "/scripts/" in name or "/tests/" in name) and name != prerequisite
            for name in archive.namelist()
        )
    changed = package / "receiving_assets/plugins/agent-remote-driver/extensions/agent-remote-driver/startup-client.mjs"
    changed.write_bytes(changed.read_bytes() + b"\n")
    assert receiving_bundle.build_mux_support()[1] != source_identity


def test_partial_runtime_support_never_falls_back_to_another_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "agent_bridge"
    (package / "receiving_assets").mkdir(parents=True)
    monkeypatch.setattr(receiving_bundle, "_package_root", lambda: package)
    with pytest.raises(FileNotFoundError):
        receiving_bundle.build_mux_support()


def test_mux_support_never_reads_the_shared_core_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    from agent_remote_driver.session_host import bundle

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    cache = tmp_path / "agent-remote-driver-bundles"
    cache.mkdir()
    poison = cache / bundle.bundle_filename()
    poison.write_bytes(b"untrusted shared archive")
    existing = set(tmp_path.iterdir())
    payload, _ = receiving_bundle.build_mux_support()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        with zipfile.ZipFile(io.BytesIO(archive.read("driver.pyz"))) as core:
            assert "agent_remote_driver/headed/launcher.py" in core.namelist()
    assert poison.read_bytes() == b"untrusted shared archive"
    assert set(tmp_path.iterdir()) == existing


def test_mux_launch_retry_preserves_exact_payload_after_core_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import portable_policy

    monkeypatch.setattr(portable_policy, "selected_context", lambda: '{"selected":"fixture"}')
    options: dict[str, Any] = {
        "state_root": "/home/operator/.agent-bridge/mux", "scope_id": "workspace",
        "attempt": "11111111-1111-4111-8111-111111111111",
        "session_id": "22222222-2222-4222-8222-222222222222",
    }
    monkeypatch.setattr(time, "localtime", lambda _: (2001, 1, 1, 0, 0, 0, 0, 1, -1))
    first = receiving_bundle.build_mux_launch("/workspace/project", **options)
    monkeypatch.setattr(time, "localtime", lambda _: (2026, 1, 1, 0, 0, 0, 0, 1, -1))
    assert receiving_bundle.build_mux_launch("/workspace/project", **options) == first


@pytest.mark.parametrize("value", ["../outside", "/absolute", "C:/outside", "a\\b", "a//b"])
def test_receiving_assets_do_not_escape_the_declared_source(tmp_path: Path, value: str) -> None:
    with pytest.raises(ValueError, match="safe relative"):
        receiving_bundle._read(tmp_path, value)


def test_provider_command_carries_selected_policy_and_exact_support(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    import hashlib
    import shlex

    from agent_bridge import portable_policy

    monkeypatch.setattr(portable_policy, "selected_context", lambda: '{"selected":"fixture"}')
    command, payload = receiving_bundle.build_mux_launch(
        "/workspace/project", state_root="/home/operator/.agent-bridge/mux",
        scope_id="workspace", attempt="11111111-1111-4111-8111-111111111111",
        session_id="22222222-2222-4222-8222-222222222222", copilot_args=["--model", "fixture"],
    )
    assert shlex.split(command)[:4] == ["python3", "-I", "-S", "-c"]
    envelope = json.loads(payload)
    assert envelope["request"]["cwd"] == "/workspace/project"
    assert envelope["request"]["policy_context"] == '{"selected":"fixture"}'
    assert hashlib.sha256(base64.b64decode(envelope["support"])).hexdigest() == envelope["request"]["support_sha256"]
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(envelope["support"]))) as archive:
        assert "repository_policy/receiving.py" in archive.namelist()
        assert "receiver.py" in archive.namelist()
        with zipfile.ZipFile(io.BytesIO(archive.read("driver.pyz"))) as core:
            assert "agent_remote_driver/headed/launcher.py" in core.namelist()
            assert "agent_remote_driver/headed/extension.mjs" in core.namelist()
            implementation = "agent_remote_driver/bridge_extension/extension.mjs"
            assert archive.read(
                "plugins/agent-bridge/extensions/agent-bridge/core/extension.mjs"
            ) == core.read(implementation)
            assert not any(name.startswith("agent_bridge/") for name in core.namelist())


def _assert_sdk_facade_loads(
    tmp_path: Path, layout: str, sdk_namespace: str,
) -> None:
    from agent_procutil.owned_process import run_caller_owned
    from agent_remote_driver.bridge_extension import extension_sources
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    node = shutil.which("node")
    assert node, "the Core SDK entrypoint control requires Node"
    root = Path(__file__).resolve().parents[3]
    bridge = root / "plugins/agent-bridge"
    selected = tmp_path / "plugins/agent-bridge"
    entrypoint = selected / "extensions/agent-bridge/extension.mjs"
    entrypoint.parent.mkdir(parents=True)
    shutil.copy2(bridge / "extensions/agent-bridge/extension.mjs", entrypoint)
    if layout in ("source", "partial-payload"):
        resources = tmp_path / "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension"
        sources = extension_sources()
        if layout == "partial-payload":
            (selected / "extensions/agent-bridge/core").mkdir()
    elif layout == "payload":
        report = _materializer().materialize_into(
            source_consumer_dir=bridge, dest_consumer_dir=selected, canonical_root=root,
        )
        assert report and all(line.startswith("OK ") for line in report), report
        resources = selected / "extensions/agent-bridge/core"
        sources = ()
    else:
        construction = tmp_path / "construction"
        if layout == "wheel":
            source = construction / "core"
            shutil.copytree(root / "libs/copilot-driver-core", source)
            output = construction / "wheels"
            output.mkdir()
            build = run_caller_owned([
                sys.executable, "-I", "-c",
                "import sys; from setuptools.build_meta import build_wheel; "
                "build_wheel(sys.argv[1])",
                str(output),
            ], cwd=source, timeout=45,
                max_stdout_bytes=256 * 1024, max_stderr_bytes=64 * 1024)
            assert build.returncode == 0, build.stderr
            built, = output.glob("*.whl")
            retained = tmp_path / built.name
        else:
            built, _ = build_session_host_bundle(construction)
            retained = tmp_path / "retained-core.pyz"
        shutil.copy2(built, retained)
        shutil.rmtree(construction)
        exported = run_caller_owned([
            sys.executable, "-I", "-S", "-c",
            "import base64,json,sys; sys.path.insert(0,sys.argv[1]); "
            "from agent_remote_driver.bridge_extension import extension_sources; "
            "print(json.dumps([(name,base64.b64encode(data).decode('ascii')) "
            "for name,data in extension_sources()]))",
            str(retained),
        ], timeout=15, max_stdout_bytes=256 * 1024, max_stderr_bytes=64 * 1024)
        assert exported.returncode == 0, exported.stderr
        import base64

        sources = tuple((name, base64.b64decode(data)) for name, data in json.loads(exported.stdout))
        assert sources == extension_sources()
        resources = selected / "extensions/agent-bridge/core"
    resources.mkdir(parents=True, exist_ok=True)
    for name, contents in sources:
        (resources / name).write_bytes(contents)
    sdk = tmp_path / f"node_modules/{sdk_namespace}/copilot-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text(json.dumps({
        "type": "module", "exports": {".": "./index.mjs", "./extension": "./extension.mjs"},
    }), encoding="utf-8")
    (sdk / "index.mjs").write_text(
        "export const approveAll = () => { throw Error('permission callback must not be added'); };\n",
        encoding="utf-8",
    )
    (sdk / "extension.mjs").write_text(
        "export const joinSession = globalThis.__joinSession;\n", encoding="utf-8",
    )
    script = """
import assert from "node:assert/strict";
import {pathToFileURL} from "node:url";
const sid = "11111111-1111-4111-8111-111111111111";
process.env.SESSION_ID = sid;
process.env.AGENT_BRIDGE_NATIVE_SESSION_ID = sid;
process.env.AGENT_BRIDGE_RECEIVING_PLUGIN_ROOT = process.argv[1];
process.env.AGENT_BRIDGE_SCOPE_ID = "fixture-scope";
process.env.AGENT_BRIDGE_CONFIG_DIR = process.argv[2];
process.env.COPILOT_HOME = process.argv[2];
for (const name of ["COPILOT_DRIVER_HEADED_CLIENT", "AGENT_BRIDGE_REMOTE_DRIVER_ROOT",
  "AGENT_BRIDGE_RETAINED_INBOX"]) delete process.env[name];
let joins = 0, subscriptions = 0;
globalThis.fetch = () => assert.fail("an absent Bridge must not cause network or provisioning");
globalThis.__joinSession = async (options) => {
  joins++;
  const modern = process.argv[5] === "@microsoft";
  assert.deepEqual(Object.keys(options).sort(), modern ? ["hooks", "interaction"] : ["commands", "hooks"]);
  const hooks = modern ? options.hooks.handlers : options.hooks;
  const commands = modern ? options.interaction.commands : options.commands;
  assert.deepEqual(Object.keys(hooks).sort(), ["onPostToolUse", "onPostToolUseFailure"]);
  assert.deepEqual(commands.map(command => command.name), ["peer"]);
  return {sessionId: sid, on: () => {subscriptions++;}, log: async () => {}};
};
if (process.argv[4] === "partial-payload") {
  await assert.rejects(import(pathToFileURL(process.argv[3]).href),
    error => error.code === "ERR_MODULE_NOT_FOUND");
  assert.equal(joins, 0);
  assert.equal(subscriptions, 0);
  console.log("partial Core payload refused; source fallback forbidden");
} else {
await import(pathToFileURL(process.argv[3]).href);
assert.equal(joins, 1);
assert.equal(subscriptions, 1);
console.log("one Core registration/delivery activation; no suite service");
}
"""
    config = tmp_path / "private-config"
    config.mkdir()
    result = run_caller_owned(
        [node, "--input-type=module", "--eval", script,
         str(selected), str(config), str(entrypoint), layout, sdk_namespace],
        timeout=15, max_stdout_bytes=64 * 1024, max_stderr_bytes=64 * 1024,
    )
    assert result.returncode == 0, result.stderr
    assert (
        "partial Core payload refused" if layout == "partial-payload"
        else "one Core registration/delivery activation"
    ) in result.stdout


@pytest.mark.parametrize("layout", ["source", "payload", "copied-core", "wheel", "partial-payload"])
def test_actual_sdk_facade_loads_the_core_without_suite_services(tmp_path: Path, layout: str) -> None:
    _assert_sdk_facade_loads(tmp_path, layout, "@microsoft")


def test_actual_sdk_facade_loads_with_legacy_only_sdk_resolution(tmp_path: Path) -> None:
    _assert_sdk_facade_loads(tmp_path, "source", "@github")


def test_provider_cli_advertises_support_without_touching_a_daemon(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import __main__

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("support packaging must not start a daemon")

    monkeypatch.setattr(__main__, "_get_client", forbidden)
    __main__.main(["receiving-support", "capabilities"])
    result = json.loads(capsys.readouterr().out)
    assert result["mux"] == {
        "version": 1, "platform": "posix", "transport": "command-stdin",
        "ensure_mux": 1, "registration": 1, "driven_by": 1,
    }
    assert json.loads(result["policy_context"])["schema"] == "agent-bridge.receiving-policy"


@pytest.mark.parametrize("capability", [None, 0, True, 2])
def test_provider_owner_check_refuses_an_unqualified_running_daemon(
    monkeypatch: pytest.MonkeyPatch, capability: object,
) -> None:
    from agent_bridge import __main__, receiving_cli

    class Client:
        def __enter__(self) -> "Client":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def health(self) -> dict[str, Any]:
            return {"ready": True, "draining": False, "capabilities": {"portable_mux": capability}}

    def selected(*, ensure: bool) -> Client:
        assert ensure is False
        return Client()

    monkeypatch.setattr(__main__, "_get_client", selected)
    with pytest.raises(RuntimeError, match="running Bridge"):
        receiving_cli._owner()


def test_provider_owner_capability_never_exposes_registration_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__

    class Client:
        _base = "http://127.0.0.1:12345"
        _token = "synthetic-registration-value"

        def __enter__(self) -> "Client":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def health(self) -> dict[str, Any]:
            return {"ready": True, "draining": False, "capabilities": {
                "portable_mux": 1, "portable_inbox": 1, "readonly_plugin_controls": 1,
            }}

    monkeypatch.setattr(__main__, "_get_client", lambda *, ensure: Client())
    __main__.main(["receiving-support", "capabilities", "--owner"])
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["owner_mux"] == 1 and result["daemon_port"] == 12345
    assert "synthetic-registration-value" not in output


def test_provider_owner_uses_the_actual_client_interface(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import __main__
    from agent_bridge.client import BridgeClient

    client = BridgeClient("http://127.0.0.1:12345", "synthetic-registration-value")
    requests: list[tuple[str, str]] = []

    def request(method: str, path: str, *args: object, **kwargs: object) -> dict[str, Any]:
        requests.append((method, path))
        return {"ready": True, "draining": False, "capabilities": {
            "portable_mux": 1, "portable_inbox": 1, "readonly_plugin_controls": 1,
        }}

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(__main__, "_get_client", lambda *, ensure: client)
    __main__.main(["receiving-support", "capabilities", "--owner"])
    result = json.loads(capsys.readouterr().out)
    assert result["owner_mux"] == 1 and result["daemon_port"] == 12345
    assert requests == [("GET", "/health")]
