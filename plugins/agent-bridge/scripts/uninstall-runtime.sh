_uninstall_external_python() {
    local root="${1:?runtime root required}" candidate selected probe
    candidate="$(
        local INSTALL_DIR="$root"
        . "$SCRIPT_DIR/installer-bootstrap.sh" || exit
        _initialize_bridge_bootstrap Inspect 30 || exit
        printf '%s' "$BRIDGE_BOOTSTRAP_PYTHON"
    )" || return 1
    probe='import sys
from pathlib import Path
assert sys.version_info >= (3, 10)
root = Path(sys.argv[1]).absolute()
assert ".." not in root.parts
roots = (root, root.resolve())
paths = (sys.argv[2], sys.executable, sys.prefix, sys.base_prefix,
         getattr(sys, "_base_executable", sys.executable))
for value in paths:
    path = Path(value).absolute()
    for actual in (path, path.resolve(strict=True)):
        assert all(not actual.is_relative_to(boundary) for boundary in roots)
sys.stdout.write(str(Path(sys.executable).resolve(strict=True)))'
    case "$candidate" in "$root"/*|*WindowsApps*) return 1 ;; esac
    selected="$("$candidate" -I -B -c "$probe" "$root" "$candidate" 2>/dev/null)" || return 1
    [[ -n "$selected" && -x "$selected" ]] || return 1
    printf '%s' "$selected"
}

_finite_runtime_uninstall() {
    local mode="$1" python helper="$SCRIPT_DIR/installer_engine_uninstall.py"
    [[ -f "$helper" && ! -L "$helper" ]] || helper="$SCRIPT_DIR/../../../libs/installer-engine/installer_engine_uninstall.py"
    python="$(_uninstall_external_python "$INSTALL_DIR")" || {
        _fail "Uninstall requires the prepared uv-managed bootstrap Python outside runtime and prefix closure; nothing removed" >&2
        return 1
    }
    "$python" -I -B "$helper" --payload-root "$PLUGIN_DIR" --plugin-id agent-bridge \
        --root "$INSTALL_DIR" --shell "$BASH" "$mode"
}
