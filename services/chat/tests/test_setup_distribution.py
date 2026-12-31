"""Installed construction controls, not selected-installation or service readiness."""

import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_procutil.owned_process import run_caller_owned


@pytest.mark.parametrize("missing", [
    "_standalone_runtime_build.py",
    "src/agent_chat_service/versioned_runtime_publication.py",
    "src/agent_chat_service/installer_dependency_config.py", "src/agent_chat_service/installer_retained_content.py",
    "src/agent_chat_service/installer_wheel_inputs.py",
    "src/agent_chat_service/installer_wheel_snapshot.py",
    "src/agent_chat_service/installer_provider_roots.py",
])
def test_independent_sdist_refuses_missing_construction_input(
    tmp_path: Path, installed_chat: SimpleNamespace, missing: str,
) -> None:
    shutil.unpack_archive(installed_chat.sdist, tmp_path, "gztar")
    project, = tmp_path.iterdir()
    project.joinpath(*missing.split("/")).unlink()
    result = run_caller_owned(
        [
            sys.executable, "-I", "-c",
            "import os,sys; os.environ.pop('PYTHONPATH',None); os.chdir(sys.argv[1]); "
            "from setuptools.build_meta import build_wheel; build_wheel(sys.argv[2])",
            str(project), str(tmp_path / "wheels"),
        ],
        timeout=30,
        max_stdout_bytes=1024 * 1024, max_stderr_bytes=1024 * 1024,
    )
    assert result.returncode != 0
    assert not list((tmp_path / "wheels").glob("*.whl"))
    assert "missing" in result.stderr or "FileNotFoundError" in result.stderr


def test_installed_constructor_preserves_the_separate_bootstrap_floor(
    tmp_path: Path, installed_chat: SimpleNamespace,
) -> None:
    result: dict[str, Any]
    probe = """
import importlib,json,sys
from pathlib import Path
import agent_chat_service as chat
root=Path(chat.__file__).parent
if sys.version_info < (3,11):
    runtime=importlib.import_module("agent_chat_service._versioned_runtime")
    sys.modules["versioned_runtime"]=runtime
    sys.path.insert(0,str(root))
    try:
        import installer_engine
    except ModuleNotFoundError as error:
        assert error.name=="tomllib"
    else:
        raise AssertionError("canonical constructor unexpectedly supports this bootstrap")
    print(json.dumps({"construction":"requires-python-3.11"}))
    raise SystemExit(0)
from agent_chat_service.construction import _construction
with _construction(installer=True) as held:
    engine=held.engine
    runtime=held.runtime
    assert Path(engine.__file__).parent == root
    assert engine.runtime is runtime
    for name in ("versioned_runtime_source","installer_engine_process","installer_dependency_policy",
                 "installer_wheel_inputs","installer_wheel_snapshot","installer_provider_roots",
                 "installer_source_wheel_cache","installer_source_build","installer_engine_health"):
        assert Path(sys.modules["agent_chat_service."+name].__file__).parent == root
        assert sys.modules[name] is sys.modules["agent_chat_service."+name]
    files=(root/"__init__.py",)
    assert engine._construction_hash(files,()) == runtime.fingerprint_source(files)
    policy=sys.modules["agent_chat_service.installer_dependency_policy"]
    assert Path(policy._configuration.__file__).parent == root
    assert Path(policy._configuration._content.__file__).parent == root
    assert callable(engine.numbered_candidate)
    assert engine.check_construction.__module__ == "agent_chat_service.installer_provider_roots"
    assert callable(runtime.remove_owned_candidate)
assert "versioned_runtime" not in sys.modules
print(json.dumps({"construction":"ready","artifact_contained":True}))
"""
    result = json.loads(installed_chat.run(
        [str(installed_chat.core_python), "-I", "-B", "-c", probe], cwd=tmp_path,
    ))
    assert result == (
        cast(dict[str, str | bool], {"construction": "requires-python-3.11"})
        if sys.version_info < (3, 11)
        else {"construction": "ready", "artifact_contained": True}
    )


def test_installed_guardians_use_the_held_wheel_bytes(
    tmp_path: Path, installed_chat: SimpleNamespace,
) -> None:
    probe = """
import base64,json,os,sys
from contextlib import nullcontext
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import patch
import agent_procutil
from agent_chat_service.construction import _construction

with _construction(installer=True) as held:
    process=sys.modules["agent_chat_service.installer_engine_process"]
    resource=Path(held.runtime.__file__).with_name("versioned_runtime_leases.py")
    original=resource.read_bytes()
    def guardian(argv, **options):
        assert options["procutil"] is agent_procutil
        packet=json.loads(process._guardian_packet(
            options["procutil"], options["runtime_path"], options["guardian_sources"],
        ))
        assert base64.b64decode(packet[resource.name]) == original
        assert base64.b64decode(packet["_installer_process.py"]) == held.sources["installer_engine_process.py"]
        procutil_entry=Path(agent_procutil.__file__)
        assert base64.b64decode(packet["_construction_procutil/__init__.py"]) == procutil_entry.read_bytes()
        return CompletedProcess(argv, 0, "verified", "")
    resource.write_bytes(original+b"\\n# changed after catalog verification\\n")
    try:
        cwd=Path.cwd()
        with patch.object(held.engine,"retained_procutil",lambda *a,**kw:nullcontext(agent_procutil)), \\
                patch.object(process,"os",SimpleNamespace(name="nt")), \\
                patch.object(process,"_retained_windows",guardian):
            result=held.engine._child(
                ["fixture-child"], inputs=held.engine.FrozenInputs(cwd,(),"fixture"),
                descriptor=None, timeout=5, cwd=cwd,
                candidate=cwd/"versions"/"1.0", environment={}, on_progress=lambda:None,
            )
        assert result.stdout == "verified"
    finally:
        resource.write_bytes(original)
    if os.name != "nt":
        helper=Path(process.__file__)
        original=helper.read_bytes()
        helper.write_bytes(b"raise AssertionError('guard reopened unverified helper')\\n")
        try:
            with patch.object(held.engine,"retained_procutil",lambda *a,**kw:nullcontext(agent_procutil)):
                result=held.engine._child(
                    [sys.executable,"-I","-c","print('verified')"],
                    inputs=held.engine.FrozenInputs(cwd,(),"fixture"), descriptor=None,
                    timeout=5, cwd=cwd, candidate=cwd/"versions"/"1.0", environment={},
                )
            assert result.stdout.strip() == "verified"
        finally:
            helper.write_bytes(original)
print(json.dumps({"guardian":"verified"}))
"""
    assert json.loads(installed_chat.run(
        [str(installed_chat.interpreter), "-I", "-B", "-c", probe], cwd=tmp_path,
    )) == {"guardian": "verified"}


def test_installed_finite_construction_does_not_retain_fork_callbacks(
    tmp_path: Path, installed_chat: SimpleNamespace,
) -> None:
    probe = """
import gc,json,os,sys,weakref
from contextlib import nullcontext
from unittest.mock import patch
from agent_chat_service.construction import _construction

if sys.argv[1] == "absent" and hasattr(os, "register_at_fork"):
    del os.register_at_fork
references=[]
observer = (
    patch.object(os, "register_at_fork", wraps=os.register_at_fork)
    if hasattr(os, "register_at_fork") else nullcontext()
)
with observer as register:
    for installer in (False, True, False, True):
        with _construction(installer=installer) as held:
            references.extend(weakref.ref(item) for item in (held.runtime,held.publication,held.launcher))
        del held
    assert register is None or not any(
        (getattr(callback,"__module__",None) or "").startswith("agent_chat_service.")
        for call in register.call_args_list for callback in call.kwargs.values()
    )
gc.collect()
assert all(reference() is None for reference in references)
print(json.dumps({"construction":"collected","observed_fork_api":register is not None}))
"""
    for mode in ("native", "absent"):
        assert json.loads(installed_chat.run(
            [str(installed_chat.core_python), "-I", "-B", "-c", probe, mode], cwd=tmp_path,
        )) == {
            "construction": "collected",
            "observed_fork_api": mode == "native" and hasattr(os, "register_at_fork"),
        }


def test_installed_construction_refuses_foreign_imports_without_mutation(
    tmp_path: Path, installed_chat: SimpleNamespace,
) -> None:
    probe = """
import json,sys
from pathlib import Path
from types import ModuleType
from agent_chat_service import construction, setup
from agent_chat_service.client import ClientError
from agent_chat_service.construction import _construction
names=("versioned_runtime","versioned_runtime_source",
       "installer_dependency_policy","installer_engine_process",
       "installer_wheel_inputs","installer_wheel_snapshot",
       "installer_provider_roots",
       "installer_source_wheel_cache","installer_source_build","installer_engine_health")
for name in names:
    foreign=ModuleType(name)
    sys.modules[name]=foreign
    try:
        with _construction(installer=True):
            raise AssertionError("foreign construction was entered")
    except ClientError as error:
        expected="construction_python_unavailable" if sys.version_info<(3,11) else (
            "construction_import_conflict"
        )
        assert error.code==expected
    else:
        raise AssertionError("foreign construction resource was accepted")
    assert sys.modules[name] is foreign
    assert not any("agent_chat_service."+item in sys.modules for item in names[1:])
    del sys.modules[name]
root=Path.cwd()
original_snapshot=construction._construction_catalog
snapshots=[]
operations={
    "status": lambda: setup.status(root,"fixture"),
    "catalog": lambda: setup.catalog(root,"fixture"),
    "install": lambda: setup.install(root,"fixture",config=root,version="1.0",project=root,uv=root,python=root),
    "recover": lambda: setup.recover(root,"fixture"),
    "uninstall": lambda: setup.uninstall(root,"fixture"),
    "prepare": lambda: construction._prepare_client({"slot":str(root),"frozen_plugin":"fixture"}),
    "client health": construction.validate_client,
    "service health": construction.validate_service,
}
construction._client_slot=lambda:root
def snapshot():
    value=original_snapshot()
    snapshots.append(value)
    return value
construction._construction_catalog=snapshot
resources=("versioned_runtime_publication","versioned_runtime_leases","runtime_launcher")
for resource in resources:
    qualified="agent_chat_service."+resource
    foreign=ModuleType(qualified)
    sys.modules[qualified]=foreign
    for operation in operations.values():
        try:
            operation()
        except ClientError as error:
            assert error.code in {"construction_import_conflict","construction_python_unavailable"}
        else:
            raise AssertionError("a consumer accepted an unowned companion")
        assert sys.modules[qualified] is foreign
    assert sys.modules.pop(qualified) is foreign
assert not snapshots
prior=None
for _ in range(2):
    with _construction() as held:
        assert held.runtime._runtime_component("versioned_runtime_publication") is held.publication
        assert held.publication._leases is held.runtime._runtime_component("versioned_runtime_leases")
        assert held.launcher is sys.modules["agent_chat_service.runtime_launcher"]
        if prior is not None:
            assert all(getattr(held,name) is not getattr(prior,name)
                       for name in ("runtime","publication","launcher"))
        prior=held
    assert not any("agent_chat_service."+name in sys.modules for name in resources)
assert len(snapshots)==2
if sys.version_info >= (3,11):
    catalog,contents=original_snapshot()
    helper_files={name for name in catalog["resource_sha256s"] if name.startswith("installer_")}
    for resource in helper_files:
        broken={**contents,resource:contents[resource]+b"\\n"}
        construction._construction_catalog=lambda:(catalog,broken)
        try:
            with _construction(installer=True):
                raise AssertionError("an altered installed helper was accepted")
        except ClientError as error:
            assert error.code=="construction_resource_changed"
        assert not any("agent_chat_service."+name[:-3] in sys.modules for name in helper_files)
print(json.dumps({"foreign_imports_preserved":len(names)}))
"""
    assert json.loads(installed_chat.run(
        [str(installed_chat.core_python), "-I", "-B", "-c", probe], cwd=tmp_path,
    )) == {"foreign_imports_preserved": 10}


def independent_inputs(
    tmp_path: Path, installed_chat: SimpleNamespace, chat_library_sdists: dict[str, Path],
) -> Path:
    inputs = tmp_path / "inputs"
    project = inputs / "services" / "chat"
    for destination, archive in (
        (project, installed_chat.sdist),
        *((inputs / "libs" / name, archive)
          for name, archive in chat_library_sdists.items()),
    ):
        unpacked = tmp_path / "unpack"
        unpacked.mkdir()
        shutil.unpack_archive(archive, unpacked, "gztar")
        extracted, = unpacked.iterdir()
        destination.parent.mkdir(parents=True, exist_ok=True)
        extracted.rename(destination)
        unpacked.rmdir()
    return project


def test_installed_constructor_builds_chat_client_from_independent_inputs(
    tmp_path: Path, installed_chat: SimpleNamespace, chat_library_sdists: dict[str, Path],
) -> None:
    result: dict[str, Any]
    project = independent_inputs(tmp_path, installed_chat, chat_library_sdists)
    uv = shutil.which("uv")
    assert uv is not None
    probe = """
import json,os,shutil,subprocess,sys
from pathlib import Path
import agent_chat_service as chat
from agent_chat_service.client import ClientError
from agent_chat_service.construction import client_candidate, service_candidate
resources=Path(chat.__file__).parent
project,root,uv=map(Path,sys.argv[1:])
if sys.version_info < (3,11):
    for constructor in (client_candidate,service_candidate):
        try:
            with constructor(root,"0.1.0+client",project=project,uv=uv,python=Path(sys.executable)):
                raise AssertionError("unsupported construction was admitted")
        except ClientError as error:
            assert error.code=="construction_python_unavailable"
        else:
            raise AssertionError("canonical constructor unexpectedly supports this bootstrap")
        assert not root.exists()
    print(json.dumps({"construction":"requires-python-3.11"}))
    raise SystemExit(0)
from agent_chat_service.construction import _construction
from agent_chat_service import hosting
import tomllib
def refuse_hosting(*args,**kwargs):
    raise AssertionError("candidate construction entered hosting")
for name in ("HostedChat","ChatStore","initialize_storage","probe_health"):
    setattr(hosting,name,refuse_hosting)
with _construction(installer=True) as held:
    engine=held.engine
    assert Path(engine.__file__).parent==resources
    stale_error=engine.ContentRepairRequired
assert not any(name in sys.modules for name in (
    "versioned_runtime","versioned_runtime_source",
    "installer_dependency_policy","installer_engine_process",
    "installer_wheel_inputs","installer_wheel_snapshot",
    "installer_provider_roots",
    "installer_source_wheel_cache","installer_source_build",
))
assert not (project.parents[1]/"libs"/"versioned-runtime").exists()
assert not (project.parents[1]/"libs"/"installer-engine").exists()
expected=("agent-chat-service","agent-endpoint-rendezvous","agent-procutil")
arguments=dict(
    project=project,uv=uv,python=Path(sys.executable),
    child_timeout=60,
)
with client_candidate(root,"0.1.0+client",**arguments) as candidate:
    assert not candidate.reused
    assert candidate.extras==("client",) and candidate.local_packages==expected
    receipt=json.loads((candidate.slot/".runtime-input-origins.json").read_text())
    assert receipt["extras"]==["client"]
    assert receipt["local_packages"]==list(expected)
    assert set(receipt["packages"])==set(expected)
    active=sys.modules["versioned_runtime"]
    assert active.is_complete(root,candidate.slot.name,expect_hash=candidate.payload_hash)
    assert {
        tomllib.loads((package/"pyproject.toml").read_text())["project"]["name"]
        for package in sys.modules["installer_engine"]._package_roots(candidate.frozen_plugin)
    }=={
        "agent-chat-service","agent-endpoint-rendezvous","agent-procutil",
        "agent-single-instance-lease","agent-zdd",
    }
    assert (candidate.frozen_plugin/"_standalone_runtime_build.py").is_file()
    frozen=candidate.frozen_plugin
assert not frozen.exists()
with _construction() as held:
    assert held.runtime.current_version(root) is None
with client_candidate(root,"0.1.0+client",**{
    **arguments,"uv":root/"absent-uv","python":root/"absent-python",
}) as reused:
    assert reused.reused and reused.local_packages==expected
with _construction() as held:
    assert held.runtime.current_version(root) is None
service_packages=(*expected,"agent-single-instance-lease")
with service_candidate(root,"0.1.0+service",**arguments) as service:
    assert not service.reused
    assert service.extras==("service",) and service.local_packages==service_packages
    receipt=json.loads((service.slot/".runtime-input-origins.json").read_text())
    assert receipt["extras"]==["service"]
    assert receipt["local_packages"]==list(service_packages)
    assert set(receipt["packages"])==set(service_packages)
    assert sys.modules["versioned_runtime"].is_complete(root,service.slot.name,expect_hash=service.payload_hash)
with service_candidate(root,"0.1.0+service",**{
    **arguments,"uv":root/"absent-uv","python":root/"absent-python",
}) as reused:
    assert reused.reused and reused.payload_hash==service.payload_hash
    assert reused.local_packages==service_packages
for constructor,version in (
    (service_candidate,"0.1.0+client"),(client_candidate,"0.1.0+service"),
):
    marker=root/"versions"/version/".install-complete.json"
    before=marker.read_bytes()
    try:
        with constructor(root,version,**arguments):
            raise AssertionError("an incompatible completed role was reused")
    except RuntimeError as error:
        assert type(error).__name__=="ContentRepairRequired" and type(error) is not stale_error
    assert marker.read_bytes()==before
with _construction() as held:
    assert held.runtime.current_version(root) is None
    python=held.runtime.slot_python(root,candidate.slot.name)
assert not (root/"last-known-good").exists()
shutil.rmtree(project.parents[1])
command=[str(python),"-I","-S","-B",
         str(candidate.slot/".runtime-bootstrap"/"runtime_launcher.py"),
         "-m","agent_chat_service.cli","catalog"]
result=subprocess.run(command,capture_output=True,text=True,timeout=30,
    creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
assert result.returncode==0,result.stdout+result.stderr
catalog=json.loads(result.stdout)
assert catalog["evidence"]=="local-installed-resource-record"
assert not catalog["release_selection_verified"]
assert not (candidate.slot/".runtime-bootstrap"/"__pycache__").exists()
refusal=subprocess.run([
    str(python),"-I","-B","-c",
    "import json,sys; from agent_chat_service.client import ClientError; "
    "from agent_chat_service.construction import _prepare_client; "
    "data={'slot':sys.prefix,'frozen_plugin':'absent'}; "
    "\\ntry: _prepare_client(data)"
    "\\nexcept ClientError as error: assert error.code=='construction_slot_complete'"
    "\\nelse: raise AssertionError('completed slot was prepared')",
],capture_output=True,text=True,timeout=30,
    creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
assert refusal.returncode==0,refusal.stdout+refusal.stderr
validation=root.parent/"validate-service.py"
validation.write_text('''
import json,os,socket,sqlite3,sys,threading
def refuse(*args,**kwargs):
    raise AssertionError("sealed service validation entered hosting")
def refuse_effect(event,args):
    if event in ("socket.__new__","sqlite3.connect","subprocess.Popen",
                 "os.mkdir","os.rename","os.remove","os.rmdir","os.chmod","os.truncate"):
        refuse()
    if event=="open" and args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND):
        refuse()
sys.addaudithook(refuse_effect)
threading.Thread.start=refuse
for operation in (socket.socket,lambda:sqlite3.connect(":memory:"),
                  lambda:threading.Thread(target=lambda:None).start()):
    try:
        operation()
    except AssertionError:
        pass
    else:
        raise AssertionError("hosting-effect guard was not active before imports")
from agent_chat_service import construction,hosting
from agent_chat_service.client import ClientError
from agent_procutil import daemon,daemon_instances
import endpoint_rendezvous,single_instance_lease
for module,names in (
    (hosting,("HostedChat","ChatStore","initialize_storage","probe_health")),
    (daemon_instances,("admit_daemon_instance",)),
    (daemon,("spawn_daemon",)),
    (single_instance_lease,("SingleInstance",)),
    (endpoint_rendezvous,("write_endpoint",)),
    (socket,("socket",)),
    (sqlite3,("connect",)),
    (threading.Thread,("start",)),
):
    for name in names:
        setattr(module,name,refuse)
try:
    construction.validate_service()
except ClientError as error:
    assert sys.argv[1:]==["bootstrap-drift"]
    assert error.code=="construction_bootstrap_invalid"
else:
    assert not sys.argv[1:]
print(json.dumps({"service_imports":True,"hosting_started":False}))
''',encoding="utf-8")
with _construction() as held:
    service_python=held.runtime.slot_python(root,service.slot.name)
service_command=[str(service_python),"-I","-S","-B",
    str(service.slot/".runtime-bootstrap"/"runtime_launcher.py"),str(validation)]
before={name:(root/name).read_bytes() if (root/name).exists() else None
        for name in ("current-version","last-known-good")}
for drift in (False,True):
    if drift:
        launcher=service.slot/".runtime-bootstrap"/"runtime_launcher.py"
        launcher.write_bytes(launcher.read_bytes()+b"\\n# fixture bootstrap drift\\n")
    checked=subprocess.run(
        service_command+(["bootstrap-drift"] if drift else []),
        capture_output=True,text=True,timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0,
    )
    assert checked.returncode==0,checked.stdout+checked.stderr
    assert json.loads(checked.stdout)=={"service_imports":True,"hosting_started":False}
assert {name:(root/name).read_bytes() if (root/name).exists() else None
        for name in before}==before
with _construction() as held:
    assert held.runtime.current_version(root) is None
assert not (root/"last-known-good").exists()
assert not (service.slot/".runtime-bootstrap"/"__pycache__").exists()
print(json.dumps({"construction":"complete","reused":True,"selected":False}))
"""
    result = json.loads(installed_chat.run(
        [
            str(installed_chat.core_python), "-I", "-B", "-c", probe,
            str(project), str(tmp_path / "runtime"), uv,
        ], cwd=tmp_path, timeout=180,
    ))
    assert result == (
        cast(dict[str, str | bool], {"construction": "requires-python-3.11"})
        if sys.version_info < (3, 11)
        else {"construction": "complete", "reused": True, "selected": False}
    )


def test_installed_selected_manual_client_update_death_recovery_and_removal(
    tmp_path: Path, installed_chat: SimpleNamespace, chat_library_sdists: dict[str, Path],
) -> None:
    project = independent_inputs(tmp_path, installed_chat, chat_library_sdists)
    uv = shutil.which("uv")
    assert uv is not None
    probe = r"""
import hashlib,json,os,shutil,subprocess,sys
from pathlib import Path
from agent_chat_service import setup
from agent_chat_service.client import ClientError
from agent_chat_service.construction import client_candidate
project,root,uv=map(Path,sys.argv[1:])
config=root.parent/"client.json"
state=root.parent/"durable-state"
state.mkdir()
(state/"sentinel").write_bytes(b"durable-conversation-state")
config.write_text(json.dumps({
    "schema":"agent-chat.client","version":1,
    "actor":{"codename":"example-agent","machine":"example-machine"},
    "state_dir":str(state),"endpoint":"https://example.invalid",
    "token_command":[sys.executable,"-c","raise AssertionError('no credentials')"],
}),encoding="utf-8")
config.chmod(0o600)
os.umask(0o002)
if sys.version_info<(3,11):
    try:
        setup.status(root,"example")
    except ClientError as error:
        assert error.code=="construction_python_unavailable"
    else:
        raise AssertionError("setup bootstrap floor was ignored")
    assert not root.exists()
    print(json.dumps({"setup":"requires-python-3.11"}))
    raise SystemExit(0)
args=dict(config=config,project=project,uv=uv,python=Path(sys.executable),version="0.1.0+first")
assert setup.status(root,"example")["state"]=="absent" and not root.exists()
assert setup.install(root,"example",**args)["state"]=="selected"
if os.name!="nt":
    assert all((root/name).stat().st_mode & 0o777 == 0o600 for name in setup._TARGETS)
first=setup.catalog(root,"example")
assert not first["release_selection_verified"] and not first["remote_verified"]
assert first["commands"][0]["argv"][:4]==[
    str(root/"versions"/args["version"]/("Scripts/python.exe" if os.name=="nt" else "bin/python")),
    "-I","-S","-B",
]
def snapshot():
    return {str(p.relative_to(root)):(p.read_bytes(),p.stat().st_ino,p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}
before=snapshot()
assert setup.status(root,"example")["state"]=="selected" and snapshot()==before
assert setup.install(root,"example",**args)["state"]=="unchanged"
code=project/"src"/"agent_chat_service"/"cli.py"
code.write_bytes(code.read_bytes()+b"\nQUALIFIED_DIFFERENT_CODE = True\n")
args["version"]="0.1.0+second"
assert setup.install(root,"example",**args)["state"]=="selected"
second=setup.catalog(root,"example")
assert first["selection"]["payload_hash"]!=second["selection"]["payload_hash"]
assert first["installed"]["resource_sha256s"]["cli.py"]!=(
    second["installed"]["resource_sha256s"]["cli.py"])
assert second["installed"]["resource_sha256s"]["cli.py"]==hashlib.sha256(code.read_bytes()).hexdigest()
previous={name:(root/name).read_bytes() for name in setup._TARGETS}
try:
    setup.install(root,"example",**{**args,"version":"0.1.0+failure","uv":root/"absent-uv"})
except (OSError,ValueError,RuntimeError):
    pass
else:
    raise AssertionError("failed candidate was selected")
assert {name:(root/name).read_bytes() for name in setup._TARGETS}==previous
assert setup.status(root,"example")["state"]=="selected"
args["version"]="0.1.0+third"
with client_candidate(root,args["version"],project=project,uv=uv,python=Path(sys.executable)):
    pass
headless={"creationflags":subprocess.CREATE_NO_WINDOW} if os.name=="nt" else {}
kill_script=r'''
import os,sys
from pathlib import Path
from agent_chat_service import setup
root,config,project,uv=map(Path,sys.argv[1:5])
point=sys.argv[5]
original=os.replace
def replace(source,target):
    original(source,target)
    if Path(target)==root/point:
        os._exit(73)
os.replace=replace
setup.install(root,"example",config=config,project=project,uv=uv,
              python=Path(sys.executable),version="0.1.0+third")
raise AssertionError("death point was not reached")
'''
for point in ("current-version","selected.json"):
    result=subprocess.run(
        [sys.executable,"-I","-B","-c",kill_script,str(root),str(config),str(project),str(uv),point],
        capture_output=True,text=True,timeout=90,**headless)
    assert result.returncode==73,result.stdout+result.stderr
    assert setup.status(root,"example")["state"]=="recovery-required"
    try:
        setup.install(root,"example",**args)
    except ClientError as error:
        assert "unresolved" in str(error)
    else:
        raise AssertionError("pending operation was ignored")
    if point=="current-version":
        recovery_death=r'''
import os,sys
from pathlib import Path
from agent_chat_service import setup
root=Path(sys.argv[1])
original=os.replace
def replace(source,target):
    original(source,target)
    if Path(target)==root/"current-version":
        os._exit(74)
os.replace=replace
setup.recover(root,"example")
'''
        result=subprocess.run([sys.executable,"-I","-B","-c",recovery_death,str(root)],
            capture_output=True,text=True,timeout=30,**headless)
        assert result.returncode==74,result.stdout+result.stderr
        assert setup.status(root,"example")["state"]=="recovery-required"
    assert setup.recover(root,"example")["state"]=="recovered"
    assert {name:(root/name).read_bytes() for name in setup._TARGETS}==previous
    assert setup.status(root,"example")["state"]=="selected"
assert setup.install(root,"example",**args)["state"]=="selected"
selected=setup.catalog(root,"example")
foreign_root=root.parent/"foreign-runtime"
setup.install(foreign_root,"foreign-example",**args)
shutil.rmtree(project.parents[1])
assert setup.catalog(root,"example")["commands"]==selected["commands"]
cli=[sys.executable,"-I","-B","-m","agent_chat_service.setup",
     "--root",str(root),"--installation-id","example"]
result=subprocess.run([*cli,"catalog"],capture_output=True,text=True,timeout=30,**headless)
assert result.returncode==0,result.stdout+result.stderr
assert json.loads(result.stdout)["commands"]==selected["commands"]
remove_death=r'''
import os,sys
from pathlib import Path
from agent_chat_service import setup
root=Path(sys.argv[1])
original=os.unlink
def unlink(path,*args,**kwargs):
    original(path,*args,**kwargs)
    if Path(path)==root/"current-version":
        os._exit(75)
os.unlink=unlink
setup.uninstall(root,"example")
'''
saved_config=config.read_bytes()
result=subprocess.run([sys.executable,"-I","-B","-c",remove_death,str(root)],
    capture_output=True,text=True,timeout=30,**headless)
assert result.returncode==75,result.stdout+result.stderr
assert setup.status(root,"example")["state"]=="recovery-required"
setup.recover(root,"example")
assert setup.status(root,"example")["state"]=="unselected"
result=subprocess.run([*cli,"status"],capture_output=True,text=True,timeout=30,**headless)
assert result.returncode==0,result.stdout+result.stderr
assert json.loads(result.stdout)["state"]=="unselected"
assert all(not (root/name).exists() for name in setup._TARGETS)
assert config.read_bytes()==saved_config and (state/"sentinel").read_bytes()==b"durable-conversation-state"
assert all((root/"versions"/name).is_dir() for name in (
    "0.1.0+first","0.1.0+second","0.1.0+third",
))
retained=subprocess.run([*selected["commands"][0]["argv"],"status"],
    capture_output=True,text=True,timeout=30,**headless)
assert retained.returncode==0,retained.stdout+retained.stderr
assert setup.uninstall(root,"example")["state"]=="unselected"
# A same-byte replacement is not the journaled physical publication object.
target=foreign_root/"selected.json"
peer=foreign_root/"foreign-selector"
peer.write_bytes(target.read_bytes())
os.replace(peer,target)
foreign=(target.read_bytes(),target.stat().st_ino)
try:
    setup.uninstall(foreign_root,"foreign-example")
except ClientError as error:
    assert "physically replaced" in str(error)
else:
    raise AssertionError("foreign selector was removed")
assert (target.read_bytes(),target.stat().st_ino)==foreign
print(json.dumps({"setup":"qualified","source_removed":True,"preserving_removal":True}))
"""
    result = json.loads(installed_chat.run(
        [
            str(installed_chat.interpreter), "-I", "-B", "-c", probe,
            str(project), str(tmp_path / "runtime"), uv,
        ], cwd=tmp_path, timeout=240,
    ))
    if sys.version_info < (3, 11):
        assert result == {"setup": "requires-python-3.11"}
        return
    assert result == {"setup": "qualified", "source_removed": True, "preserving_removal": True}
