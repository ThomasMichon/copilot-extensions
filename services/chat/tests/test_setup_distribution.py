"""Installed construction controls, not selected-installation or service readiness."""

import json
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
from agent_chat_service.catalog import _construction_catalog
from agent_chat_service.construction import _engine, _verified_runtime
runtime=_verified_runtime(*_construction_catalog())
engine=_engine()
assert Path(engine.__file__).parent == root
assert engine.runtime is runtime
for name in ("versioned_runtime_source","installer_engine_process","installer_dependency_policy",
             "installer_wheel_inputs","installer_wheel_snapshot",
             "installer_provider_roots",
             "installer_source_wheel_cache","installer_source_build","installer_engine_health"):
    assert Path(sys.modules["agent_chat_service."+name].__file__).parent == root
    assert name not in sys.modules
assert "versioned_runtime" not in sys.modules
files=(root/"__init__.py",)
assert engine._construction_hash(files,()) == runtime.fingerprint_source(files)
assert "versioned_runtime" not in sys.modules
policy=sys.modules["agent_chat_service.installer_dependency_policy"]
assert Path(policy._configuration.__file__).parent == root
assert Path(policy._configuration._content.__file__).parent == root
assert callable(engine.numbered_candidate)
assert engine.check_construction.__module__ == "agent_chat_service.installer_provider_roots"
assert callable(runtime.remove_owned_candidate)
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


def test_installed_construction_refuses_foreign_imports_without_mutation(
    tmp_path: Path, installed_chat: SimpleNamespace,
) -> None:
    probe = """
import importlib.util,json,sys
from pathlib import Path
from types import ModuleType
import agent_chat_service
from agent_chat_service import construction
from agent_chat_service.client import ClientError
from agent_chat_service.construction import _construction_imports, _engine
names=("versioned_runtime","versioned_runtime_source",
       "installer_dependency_policy","installer_engine_process",
       "installer_wheel_inputs","installer_wheel_snapshot",
       "installer_provider_roots",
       "installer_source_wheel_cache","installer_source_build","installer_engine_health")
for name in names:
    foreign=ModuleType(name)
    sys.modules[name]=foreign
    try:
        _engine()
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
if sys.version_info >= (3,11):
    runtime_name="agent_chat_service._versioned_runtime"
    runtime_path=Path(agent_chat_service.__file__).with_name("_versioned_runtime.py")
    unowned=ModuleType(runtime_name)
    unowned.__file__=str(runtime_path)
    unowned.__spec__=importlib.util.spec_from_file_location(runtime_name,runtime_path)
    sys.modules[runtime_name]=unowned
    try:
        _engine()
    except ClientError as error:
        assert error.code=="construction_import_conflict"
    else:
        raise AssertionError("an unowned preloaded runtime was accepted")
    assert sys.modules[runtime_name] is unowned
    assert not any(name in sys.modules for name in names)
    del sys.modules[runtime_name]
    companion=runtime_name+"_versioned_runtime_leases"
    occupied=ModuleType(companion)
    sys.modules[companion]=occupied
    try:
        _engine()
    except ClientError as error:
        assert error.code=="construction_import_conflict"
    else:
        raise AssertionError("an occupied runtime companion was accepted")
    assert sys.modules.pop(companion) is occupied
    assert runtime_name not in sys.modules
    assert not any(name in sys.modules for name in names)
    original_catalog=construction._construction_catalog
    catalog,contents=original_catalog()
    catalog["resource_sha256s"]["versioned_runtime_construction.py"]="0"*64
    construction._construction_catalog=lambda:(catalog,contents)
    try:
        _engine()
    except ClientError as error:
        assert error.code=="construction_resource_changed"
    else:
        raise AssertionError("a runtime companion differing from its receipt was executable")
    assert runtime_name not in sys.modules and companion not in sys.modules
    assert not any(name in sys.modules for name in names)
    catalog,contents=original_catalog()
    helper_files={name for name in catalog["resource_sha256s"] if name.startswith("installer_")}
    helper_names={name[:-3]: "agent_chat_service."+name[:-3] for name in helper_files}
    for resource in sorted(helper_files):
        broken=dict(contents)
        broken[resource]+=b"\\n"
        construction._construction_catalog=lambda:(catalog,broken)
        try:
            _engine()
        except ClientError as error:
            assert error.code=="construction_resource_changed", (resource,error.code)
        else:
            raise AssertionError(f"unverified {resource} reached construction")
        assert not any(name in sys.modules for name in (*helper_names, *helper_names.values()))
    construction._construction_catalog=original_catalog
    package=runtime_path.parent
    opened=set()
    original_open=Path.open
    def open_once(path,*args,**kwargs):
        if path.parent==package and path.name in helper_files:
            assert path.name not in opened, f"reopened verified helper {path.name}"
            opened.add(path.name)
        return original_open(path,*args,**kwargs)
    Path.open=open_once
    try:
        engine=_engine()
    finally:
        Path.open=original_open
    assert opened==helper_files
    modules={name:sys.modules[qualified] for name,qualified in helper_names.items()}
    config=modules["installer_dependency_config"]
    assert modules["installer_dependency_policy"]._configuration is config
    assert config._arguments is modules["installer_dependency_arguments"]
    assert config._content is modules["installer_retained_content"]
    alias="installer_engine_short_slot"
    qualified="agent_chat_service."+alias
    verified=sys.modules[qualified]
    for owned_name in (*helper_names.values(),companion):
        bound=sys.modules[owned_name]
        for replacement in (None, ModuleType(owned_name)):
            if replacement is None:
                del sys.modules[owned_name]
            else:
                sys.modules[owned_name]=replacement
            try:
                with _construction_imports(engine):
                    raise AssertionError("altered module reached construction")
            except ClientError as error:
                assert error.code=="construction_import_conflict"
            assert sys.modules.get(owned_name) is replacement
            assert alias not in sys.modules
            sys.modules[owned_name]=bound
    catalog,contents=original_catalog()
    catalog["resource_sha256s"]["installer_engine_health.py"]="0"*64
    construction._construction_catalog=lambda:(catalog,contents)
    def lend_cached():
        with _construction_imports(engine):
            pass
    for operation in (_engine,lend_cached):
        try:
            operation()
        except ClientError as error:
            assert error.code=="construction_import_conflict"
        else:
            raise AssertionError("a different verified inventory reused old resource objects")
    assert alias not in sys.modules
    construction._construction_catalog=original_catalog
    foreign=ModuleType(alias)
    sys.modules[alias]=foreign
    try:
        with _construction_imports(engine):
            raise AssertionError("an occupied module name was lent")
    except ClientError as error:
        assert error.code=="construction_import_conflict"
    assert sys.modules.pop(alias) is foreign
    try:
        with _construction_imports(engine):
            assert sys.modules[alias] is verified
            raise RuntimeError("controlled constructor error")
    except RuntimeError as error:
        assert str(error)=="controlled constructor error"
    assert alias not in sys.modules and _engine() is engine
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
from agent_chat_service.construction import _engine
from agent_chat_service import hosting
import tomllib
def refuse_hosting(*args,**kwargs):
    raise AssertionError("candidate construction entered hosting")
for name in ("HostedChat","ChatStore","initialize_storage","probe_health"):
    setattr(hosting,name,refuse_hosting)
engine=_engine()
runtime=engine.runtime
assert Path(engine.__file__).parent==resources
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
    assert runtime.is_complete(root,candidate.slot.name,expect_hash=candidate.payload_hash)
    assert {
        tomllib.loads((package/"pyproject.toml").read_text())["project"]["name"]
        for package in engine._package_roots(candidate.frozen_plugin)
    }=={
        "agent-chat-service","agent-endpoint-rendezvous","agent-procutil",
        "agent-single-instance-lease","agent-zdd",
    }
    assert (candidate.frozen_plugin/"_standalone_runtime_build.py").is_file()
    frozen=candidate.frozen_plugin
assert not frozen.exists()
assert not any(name in sys.modules for name in (
    "installer_engine", "installer_dependency_policy", "installer_dependency_config",
    "installer_engine_health", "installer_engine_short_slot", "versioned_runtime",
))
assert runtime.current_version(root) is None
with client_candidate(root,"0.1.0+client",**{
    **arguments,"uv":root/"absent-uv","python":root/"absent-python",
}) as reused:
    assert reused.reused and reused.local_packages==expected
assert runtime.current_version(root) is None
service_packages=(*expected,"agent-single-instance-lease")
with service_candidate(root,"0.1.0+service",**arguments) as service:
    assert not service.reused
    assert service.extras==("service",) and service.local_packages==service_packages
    receipt=json.loads((service.slot/".runtime-input-origins.json").read_text())
    assert receipt["extras"]==["service"]
    assert receipt["local_packages"]==list(service_packages)
    assert set(receipt["packages"])==set(service_packages)
    assert runtime.is_complete(root,service.slot.name,expect_hash=service.payload_hash)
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
    except engine.ContentRepairRequired:
        pass
    assert marker.read_bytes()==before
assert runtime.current_version(root) is None
assert not (root/"last-known-good").exists()
shutil.rmtree(project.parents[1])
python=runtime.slot_python(root,candidate.slot.name)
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
service_python=runtime.slot_python(root,service.slot.name)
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
assert runtime.current_version(root) is None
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
