"""Replay a previously attested Main release in a disposable Manager installation."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from agent_procutil import no_window_kwargs


ROOT = Path(__file__).resolve().parents[4]
COMMIT = "88bae49e38c375e3859e68a41c3680e8b259afd0"
INDEX = "8fdf3531e47cb051220888bb7fee69d14053441ea734aea1fa39b0f950f8c81a"
BUNDLE = "08856b36ab62604bba86f0ad6930b9f1556e63ff3a3aa44623dac2c34f801c33"


def test_retained_manager_installs_independently_admitted_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    variables = ("MANAGER_TEST_RELEASE_DIRECTORY", "MANAGER_TEST_SOURCE_REPOSITORY", "MANAGER_TEST_RETAINED_SLOT")
    if not all(os.environ.get(key) for key in variables):
        pytest.skip("requires the retained Manager slot and published historical release fixtures")
    release, repository, old = [Path(os.environ[key]) for key in variables]
    assert old.name == "0.7.251-dev1" and os.environ["COPILOT_EXTENSIONS_TEST_CONTAINED"] == "1"
    record = (release / "python-artifacts.json").read_bytes()
    assert hashlib.sha256(record).hexdigest() == INDEX
    index = json.loads(record)
    entry, = [e for e in index["artifacts"] if e.get("component") == "worktree-manager"]
    bundle = release / entry["filename"]
    assert entry["sha256"] == BUNDLE == hashlib.sha256(bundle.read_bytes()).hexdigest()

    from materialize_launch_wrapper_assets import materialize_into

    payload = tmp_path / "engine"
    payload.mkdir()
    plugin = ROOT / "plugins/agent-worktrees"
    report = materialize_into(source_consumer_dir=plugin, dest_consumer_dir=payload, canonical_root=ROOT)
    assert report and all(row.startswith("OK ") for row in report), report
    source = tmp_path / "source"
    subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", "--", str(repository), str(source)],
                   check=True, **no_window_kwargs())
    subprocess.run(["git", "-C", str(source), "remote", "set-url", "origin",
                    "https://github.com/ThomasMichon/copilot-extensions.git"], check=True, **no_window_kwargs())
    reader = payload / "scripts/project-manager-release"
    kwargs = dict(cwd=tmp_path, check=True, **no_window_kwargs())
    validate = """
import json,sys
from pathlib import Path
provider,release,source=map(Path,sys.argv[1:])
sys.path[:0]=[str(provider/p) for p in ('tools','libs/installer-engine','libs/versioned-runtime','libs/installation-context')]
from artifact_bundle_validation import validate_bundle_binding
entry,=[e for e in json.loads((release/'python-artifacts.json').read_text())['artifacts'] if e.get('component')=='worktree-manager']
validate_bundle_binding(release/entry['filename'],entry,candidate_root=source)
"""
    source_data = release.parent / "inputs/source"
    legacy = old / "payload/scripts/runtime-input-provider"
    rejected = subprocess.run(
        [sys.executable, "-I", "-B", "-c", validate, str(legacy), str(release), str(source_data)],
        cwd=tmp_path, capture_output=True, text=True, **no_window_kwargs(),
    )
    assert rejected.returncode and "standalone build helper differs from trusted builder" in rejected.stderr
    subprocess.run([sys.executable, "-I", "-B", "-c", validate, str(reader), str(release), str(source_data)], **kwargs)

    # Only GitHub transport is replayed. Keep the published index, bundle and
    # both attestation subjects pinned independently of the files under test.
    prepare = """
import hashlib,json,sys,time,subprocess
from pathlib import Path
provider,release,repo,out=map(Path,sys.argv[1:5]); commit,index_sha,bundle_sha=sys.argv[5:]
sys.path.insert(0,str(provider/'tools'))
import bootstrap_manager_release as r
raw=(release/'python-artifacts.json').read_bytes()
index=json.loads(raw);tag='python-artifacts-'+index['dev_head']
documents={'python-artifacts.json':index_sha,**{e['filename']:e['sha256'] for e in index['artifacts']}}
rows=[dict(id=i,name=k,state='uploaded',digest='sha256:'+v) for i,(k,v) in enumerate(documents.items(),1)]
def run(argv,**kw):
    if argv[:2]==['attestation','verify']:
        p=Path(argv[2]); assert hashlib.sha256(p.read_bytes()).hexdigest() in (index_sha,bundle_sha)
        assert argv[argv.index('--signer-digest')+1]==index['admission']['signer_digest']
        data=''
    elif '/releases/tags/' in argv[-1]:
        data=json.dumps(dict(id=1,draft=False,prerelease=True,tag_name=tag,assets=[]))
    elif '/git/ref/tags/' in argv[-1]:
        data=json.dumps(dict(object=dict(type='commit',sha=index['dev_head'])))
    elif '--paginate' in argv:
        data=json.dumps([rows])
    else:
        assert argv[1].startswith('repos/ThomasMichon/copilot-extensions/releases/assets/')
        name=rows[int(argv[1].split('/')[-1])-1]['name'];data=(release/name).read_bytes()
    return subprocess.CompletedProcess(argv,0,data,'')
import shutil
print(r.prepare_snapshot(repo,commit,'ThomasMichon/copilot-extensions',out,Path(shutil.which('uv')),
                         time.monotonic()+600,component='worktree-manager',runner=run))
"""
    destination = tmp_path / "prepared"
    observed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", prepare, str(reader), str(release), str(source),
         str(destination), COMMIT, INDEX, BUNDLE], cwd=tmp_path, capture_output=True, text=True, **no_window_kwargs(),
    )
    assert observed.returncode == 0, observed.stderr[-4000:]
    snapshot = destination / "profile/snapshot"
    root = tmp_path / "manager"
    installed = root / "versions" / old.name
    shutil.copytree(old, installed)
    (root / "current-version").write_text(old.name, encoding="utf-8")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    python = installed / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    entrypoint = installed / "payload/scripts/runtime_install.py"
    observed = subprocess.run(
        [str(python), "-I", "-S", "-B", str(entrypoint), "--root", str(root),
         "--install-source", str(snapshot), "--", "--version"], cwd=tmp_path,
        capture_output=True, text=True, **no_window_kwargs(),
    )
    assert observed.returncode == 0, observed.stderr[-4000:]
    selected = (root / "current-version").read_text(encoding="utf-8").strip()
    assert selected.startswith("0.7.261-dev1+source." + COMMIT)
    assert (root / "versions" / selected / ".install-complete.json").is_file()
