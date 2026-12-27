from pathlib import Path
import subprocess
import sys
import zipfile

import pytest


@pytest.mark.parametrize("legacy", [False, True])
def test_host_exports_each_required_procutil_member_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool,
) -> None:
    root = Path(__file__).resolve().parents[3]
    for library in ("agent-procutil", "copilot-driver-core", "repository-policy"):
        monkeypatch.syspath_prepend(str(root / "libs" / library / "src"))
    from agent_procutil import no_window_kwargs
    from agent_remote_driver.session_host import bundle

    assert Path(bundle.__file__).resolve().is_relative_to(root / "libs" / "copilot-driver-core")
    monkeypatch.setattr(bundle, "_policy_sources", lambda: ())
    archive_path, _ = bundle.build_session_host_bundle(tmp_path, legacy=legacy)
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.namelist()
        assert len(members) == len(set(members))
        assert members.count("agent_procutil/_windows_owned_output.py") == 1
        assert members.count("agent_remote_driver/windows_env.py") == 1
    result = subprocess.run(
        [
            sys.executable, "-I", "-S", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from agent_procutil._daemon_instance_store import require_declaration",
            str(archive_path),
        ],
        cwd=tmp_path, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
