"""Bridge normalizes its setup root before any Python prerequisite is available."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("case", (
    "relative", "parent", "empty", "root", "double-root", "triple-root",
    "home", "home-child", "known-user", "unknown-user", "quote", "backslash", "newline",
    "cwd-newline", "cwd-double-newline", "cwd-newline-empty", "argument-trailing-newline",
    "cwd-root", "cwd-root-empty", "cwd-root-parent",
    "home-root", "home-root-empty", "home-root-bare", "home-root-double",
    "home-trailing-separators", "known-user-root", "known-user-root-empty", "known-user-root-bare",
))
def test_bridge_install_path_never_uses_ambient_python(
    tmp_path: Path, case: str, record_property: Callable[[str, object], None],
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX installer path grammar")
    import pwd

    user = pwd.getpwuid(os.getuid()).pw_name
    values = {
        "relative": "child/../state", "parent": "../state/./", "empty": "", "root": "/../",
        "double-root": "//server/share/../state", "triple-root": "///server/./state",
        "home": "~", "home-child": "~/child/../state", "known-user": f"~{user}/state",
        "unknown-user": "~bridge-fixture-nonexistent-user/state", "quote": "owner's state/child/../state",
        "backslash": r"parent/../literal\backslash/state", "newline": "parent/../line\nbreak/state",
        "cwd-newline": "state", "cwd-double-newline": "state", "cwd-newline-empty": "",
        "argument-trailing-newline": "line\n",
        "cwd-root": str(tmp_path).lstrip("/") + "/state",
        "cwd-root-empty": "",
        "cwd-root-parent": "../" + str(tmp_path).lstrip("/") + "/state",
        "home-root": "~/state", "home-root-empty": "~/", "home-root-bare": "~",
        "home-root-double": "~/state", "home-trailing-separators": "~/state",
        "known-user-root": "~bridge-fixture-root-user/state",
        "known-user-root-empty": "~bridge-fixture-root-user/",
        "known-user-root-bare": "~bridge-fixture-root-user",
    }
    value = values[case]
    source = (ROOT / "plugins/agent-bridge/scripts/install.sh").read_text()
    function = re.search(r"^_normalize_install_dir\(\) \{.*?^\}", source, re.M | re.S)
    assert function
    start = source.index('. "$SCRIPT_DIR/installer-bootstrap.sh"\n')
    fragment = source[start:source.index("\nPUBLISH_GLOBAL_BINSTUBS=true", start)]
    bash = shutil.which("bash")
    assert bash
    tools = tmp_path / "tools"
    tools.mkdir()
    marker = tmp_path / "ambient-ran"
    for name in ("python", "python3", "py"):
        poison = tools / name
        poison.write_text('#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n')
        poison.chmod(0o700)
    for name in ("getent", "dscacheutil", "sed"):
        if name == "getent" and case.startswith("known-user-root"):
            continue
        if executable := shutil.which(name):
            (tools / name).symlink_to(executable)
    if case.startswith("known-user-root"):
        lookup = tools / "getent"
        lookup.write_text(
            "#!/bin/sh\nprintf '%s\\n' 'bridge-fixture-root-user:x:123:123:fixture:/:/bin/sh'\n"
        )
        lookup.chmod(0o700)
    environment = {key: item for key, item in os.environ.items() if key not in {"BASH_ENV", "ENV"}}
    environment.update(PATH=str(tools), AMBIENT_MARKER=str(marker))
    cwd = tmp_path
    if case.startswith("cwd-root"):
        cwd = Path("/")
    elif case.startswith("cwd-"):
        cwd = tmp_path / ("line\n\n" if case == "cwd-double-newline" else "line\n")
        cwd.mkdir()
    expanded = os.path.expanduser(value)
    if case.startswith("home-root"):
        environment["HOME"] = "//" if case == "home-root-double" else "/"
        expanded = "/state" if value.endswith("state") else "/"
    elif case == "home-trailing-separators":
        environment["HOME"] = str(tmp_path / "home") + "///"
        expanded = str(tmp_path / "home/state")
    elif case.startswith("known-user-root"):
        expanded = "/state" if value.endswith("state") else "/"
    expected = os.path.normpath(os.path.join(str(cwd.resolve()), expanded))
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c",
         "set -eu\n" + function.group() + '\nINSTALL_DIR="$1"\nSCRIPT_DIR="$2"\n'
         + fragment + '\nprintf "%s\\n" "$INSTALL_DIR"\n',
         "bridge-path", value, str(ROOT / "plugins/agent-bridge/scripts")],
        cwd=cwd, env=environment, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected + "\n"
    assert not marker.exists()
    record_property("bridge_install_path", json.dumps({
        "case": case, "ambient_calls": 0, "network": "disabled",
    }))
