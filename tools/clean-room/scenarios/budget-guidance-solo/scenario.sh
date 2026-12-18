#!/usr/bin/env bash
set -uo pipefail

_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${CR_LIB:-$_SELF_DIR/../../lib/clean-room-lib.sh}"
export CR_SCENARIO_NAME=budget-guidance-solo
cr_init

phase 0 "fresh credential-free environment and candidate source"
# The shared helper records tool versions, PATH, and config presence, not values.
if ! envdump; then
    jam "path-binstub" "environment snapshot failed" "inspect the disposable toolchain"
    cr_finalize
fi
if ! capture "python-prerequisite" -- python3 -I -c \
    'import sys; sys.exit("Python 3.10+ is required") if sys.version_info < (3, 10) else print(sys.version)'; then
    jam "pythonpath" "scenario requires Python 3.10+" "use the documented base-image toolchain"
    cr_finalize
fi
if ! capture "node-prerequisite" -- node -e \
    'if (Number(process.versions.node.split(".")[0]) < 20) { console.error("Node.js 20+ is required"); process.exit(1); } console.log(process.versions.node);'; then
    jam "node-prerequisite" "scenario requires Node.js 20+" "use the documented base-image toolchain"
    cr_finalize
fi
SOURCE="${CR_HARNESS_MOUNT:-}"
if [ -z "$SOURCE" ] || [ ! -f "$SOURCE/plugins/budget-guidance/extensions/budget-guidance/extension.mjs" ]; then
    jam "path-binstub" "candidate source is absent" "pass --harness-mount <candidate checkout>"
    cr_finalize
fi
if [ -d "$HOME/.budget-guidance" ] || [ -e "$HOME/.local/bin/budget-guidance" ] \
    || [ -L "$HOME/.local/bin/budget-guidance" ]; then
    jam "path-binstub" "runtime or binstub already exists" "use a fresh scenario container"
    cr_finalize
fi
pass "no existing budget runtime or binstub"
if ! SOURCE_HASH="$(sha256sum "$SOURCE/plugins/budget-guidance/extensions/budget-guidance/extension.mjs" | cut -d' ' -f1)"; then
    jam "path-binstub" "candidate entry hash failed" "inspect the candidate source"
    cr_finalize
fi
cr_meta "source_entry_sha256" "$SOURCE_HASH"
if ! FRESH="$(mktemp -d)"; then
    jam "path-binstub" "candidate temporary directory creation failed" "inspect the disposable filesystem"
    cr_finalize
fi
trap 'rm -rf -- "$FRESH"' EXIT
if ! capture "copy-candidate" -- python3 -I - "$SOURCE" "$FRESH" <<'PY'
import shutil
import sys
from pathlib import Path

source, fresh = map(Path, sys.argv[1:])
sys.path.insert(0, str(source / "tools"))
from launch_wrapper_assets_ref import load_manifest_groups

ignore = shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache", "build", "dist")
plugin = source / "plugins/budget-guidance"
candidate = fresh / "plugins/budget-guidance"
shutil.copytree(plugin, candidate, ignore=ignore)
for assets in load_manifest_groups(plugin, manifest_name="packaged-assets.json"):
    destination = assets.payload_dir(plugin_dir=candidate)
    destination.mkdir(parents=True, exist_ok=True)
    for name in assets.files:
        shutil.copyfile(assets.canonical_dir(repo_root=source) / name, destination / name)
PY
then
    jam "path-binstub" "candidate copy failed" "inspect copy-candidate.log"
    cr_finalize
fi

phase 1 "isolated foreground extension contract"
if capture "extension-fixture" -- timeout 30 node --test "$FRESH/plugins/budget-guidance/tests/host-quota.test.mjs"; then
    pass "copied extension entry passes without live session or SDK credentials"
else
    jam "path-binstub" "isolated extension fixture failed" "inspect extension-fixture.log"
fi
cr_finalize
