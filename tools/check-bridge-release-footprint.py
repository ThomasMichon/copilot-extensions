#!/usr/bin/env python3
"""Keep the released agent-bridge plugin small and its runtime paths released.

Main is the install form. Bulky Bridge contract evidence and tests stay on Dev
(``.promotionignore`` files, mirrored in ``tools/promotion-release-scope-patterns.json``) so a plugin install or update
downloads only what the runtime uses. This check fails when:

  A. one of those dev-only trees is no longer excluded from Main;
  B. a Bridge manifest or pyproject path dependency names a path that does
     not reach Main (the installed plugin would miss a runtime input). Paths
     are resolved both in Dev and in the composed tree, so generated asset
     destinations and rewritten vendored dependency paths are checked too.
     Each asset group member is resolved at its installed ``payloadDir``
     and its ``canonicalDir``, so excluding one asset file is caught;
  C. the installed Bridge plugin grows past its byte budget. The size is
     measured on a scratch tree composed by Main's own materialization, so
     vendored libs and every generated copy count, with release scope
     applied at each installed destination.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import promotion_release_scope as scope_io  # noqa: E402

BRIDGE = "plugins/agent-bridge"
DEV_ONLY = (
    "contract/fixtures/http", "contract/inputs", "contract/provenance", "contract/source-blobs", "tests",
)
RELEASED_BYTE_BUDGET = 25 * 1024 * 1024
# Main materialization reads its canonical application installer from the composed tree.
INSTALLER_ENGINE = "libs/installer-engine"


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _relative(root: Path, target: Path) -> str | None:
    resolved_root = root.resolve()
    target = target.resolve()
    if not target.is_relative_to(resolved_root):
        return None
    return target.relative_to(resolved_root).as_posix()


def dependency_roots(root: Path) -> list[str]:
    """Repository paths of the libs Bridge's pyproject names by path."""
    plugin = root / BRIDGE
    if not (plugin / "pyproject.toml").is_file():
        return []
    pyproject = (plugin / "pyproject.toml").read_text(encoding="utf-8")
    found: list[str] = []
    for value in re.findall(r'path\s*=\s*"([^"]+)"', pyproject):
        target = plugin / value.rstrip("/")
        relative = _relative(root, target)
        if target.exists() and relative is not None and relative not in found:
            found.append(relative)
    return found


def compose_bridge(
    root: Path, tracked: list[str], compose: Callable[[Path], list[str]] | None = None,
) -> tuple[dict[str, int], set[str]]:
    """Sizes of released files and runtime references in the composed Bridge plugin.

    Copies the released tracked files into a scratch tree and runs Main's own
    materialization there, so every copy promotion adds (vendored libs,
    installer and launch-wrapper assets, packaged extensions) is measured at
    its installed destination after release filtering. Runtime references are
    resolved in that tree before it is discarded.
    """
    scope = scope_io.load_scope(root)
    assert scope is not None
    if compose is None:
        import materialize_main

        def compose(dest: Path) -> list[str]:
            return materialize_main.materialize(dest, canonical_root=root)

    with tempfile.TemporaryDirectory(prefix="bridge-footprint-") as scratch:
        dest = Path(scratch)
        for path in tracked:
            source = root / path
            if scope.released(path) and source.is_file():
                (dest / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest / path)
        skipped = [line for line in compose(dest) if line.startswith("SKIP")]
        if skipped:
            raise RuntimeError("Main materialization refused: " + "; ".join(skipped))
        plugin = dest / BRIDGE
        sizes = {
            relative: file.stat().st_size for file in plugin.rglob("*")
            if file.is_file() and scope.released(relative := file.relative_to(dest).as_posix())
        }
        return sizes, manifest_references(dest)


def _asset_groups(value: object) -> Iterator[dict[str, object]]:
    if isinstance(value, dict):
        if isinstance(value.get("files"), list) and ("payloadDir" in value or "canonicalDir" in value):
            yield value
        for item in value.values():
            yield from _asset_groups(item)
    elif isinstance(value, list):
        for item in value:
            yield from _asset_groups(item)


def _asset_group_references(root: Path, plugin: Path, data: object) -> set[str]:
    """Group members resolved at their installed (payload) and canonical locations."""
    refs: set[str] = set()
    for group in _asset_groups(data):
        bases = []
        if isinstance(group.get("payloadDir"), str):
            bases.append(plugin / str(group["payloadDir"]))
        if isinstance(group.get("canonicalDir"), str):
            bases.append(root / str(group["canonicalDir"]))
        members = group["files"]
        if not isinstance(members, list):
            continue
        for member in members:
            if not isinstance(member, str) or not member.strip():
                continue
            for base in bases:
                target = base / member.strip()
                relative = _relative(root, target)
                if target.exists() and relative is not None:
                    refs.add(relative)
    return refs


def manifest_references(root: Path) -> set[str]:
    """Existing repository paths named by Bridge manifests and its pyproject."""
    plugin = root / BRIDGE
    refs = set(dependency_roots(root))
    for manifest in sorted(plugin.glob("*.json")):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        refs |= _asset_group_references(root, plugin, data)
        for value in _strings(data):
            value = value.strip().rstrip("/")
            if not value or "://" in value or any(c.isspace() for c in value):
                continue
            if "/" not in value:
                # A bare file name is relative to the manifest's plugin.
                target = plugin / value
                relative = _relative(root, target)
                if target.exists() and relative is not None:
                    refs.add(relative)
                continue
            for base in (plugin, plugin.parent, root):
                target = base / value
                relative = _relative(root, target)
                if target.exists() and relative is not None:
                    refs.add(relative)
    return refs


def problems(root: Path, sizes: dict[str, int], composed_refs: set[str] | None = None) -> list[str]:
    scope = scope_io.load_scope(root)
    if scope is None:
        return [f"missing {scope_io.POLICY_PATH}"]
    found = [
        f"{BRIDGE}/{name} must stay excluded from Main"
        for name in DEV_ONLY if scope.released(f"{BRIDGE}/{name}")
    ]
    refs = manifest_references(root) | (composed_refs or set())
    if not refs:
        found.append(f"no runtime paths resolved from {BRIDGE} manifests")
    found += [f"Bridge runtime path is not released: {ref}" for ref in sorted(refs) if not scope.released(ref)]
    size = sum(sizes.values())
    if size >= RELEASED_BYTE_BUDGET:
        found.append(f"released {BRIDGE} is {size} bytes; budget is {RELEASED_BYTE_BUDGET}")
    return found


GATE_INPUTS = (
    f"{BRIDGE}/", "libs/", "worktree-manager/bin/", ".github/workflows/ci.yml",
    ".promotionignore", "plugins/.promotionignore",
    "tools/check-bridge-release-footprint.py", "tools/promotion-release-scope",
    "tools/promotion_release_scope.py", "tools/materialize_", "tools/application_sources.py",
    "tools/uv_editable_ref.py", "tools/nested_uv_editable_ref.py",
)


_FILE_POINTER_RE = re.compile(rb"^<!--\s*VENDOR_POINTER:\s*source=(\S+)\s+kind=file\s*-->\s*$")


def pointer_sources(root: Path) -> set[str]:
    """Canonical sources of Bridge file pointers, whose bytes Main copies in."""
    found: set[str] = set()
    for path in (root / BRIDGE).rglob("*"):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as f:
                first = f.readline(512)
        except OSError:
            continue
        match = _FILE_POINTER_RE.match(first.rstrip(b"\r\n"))
        if match:
            found.add(match.group(1).decode("utf-8", "replace").strip("/"))
    return found


def gate_inputs(root: Path) -> set[str]:
    """Path prefixes whose change can alter the composed Bridge plugin.

    Asset group sources come from the Bridge manifests and file-pointer
    sources from the Bridge tree, so a new canonical input is gated without
    editing this list.
    """
    inputs = set(GATE_INPUTS) | pointer_sources(root)
    for manifest in sorted((root / BRIDGE).glob("*.json")):
        for group in _asset_groups(json.loads(manifest.read_text(encoding="utf-8"))):
            canonical = group.get("canonicalDir")
            members = group["files"]
            if isinstance(canonical, str) and isinstance(members, list):
                inputs |= {
                    f"{canonical.strip('/')}/{member.strip()}" for member in members
                    if isinstance(member, str) and member.strip()
                }
    return inputs


def needed(root: Path, event: str, changed: list[str] | None) -> bool:
    """PRs run when a gate input changed; other events and unknown diffs run."""
    if event != "pull_request" or changed is None:
        return True
    inputs = gate_inputs(root)
    return any(path.startswith(prefix) for path in changed for prefix in inputs)


def _changed(base: str, head: str) -> list[str] | None:
    if not base or not head:
        return None
    result = subprocess.run(
        ["git", "diff", "--name-only", base, head], cwd=ROOT, capture_output=True, text=True,
    )
    return result.stdout.splitlines() if result.returncode == 0 else None


def main() -> int:
    if sys.argv[1:] == ["--needed"]:
        env = os.environ
        run = needed(ROOT, env.get("EVENT", ""), _changed(env.get("BASE", ""), env.get("HEAD", "")))
        print(f"run={str(run).lower()}")
        return 0
    listing = subprocess.run(
        # Source-app embedding resolves vendored names against the canonical inventory.
        ["git", "ls-files", "-z", "--cached", "--", BRIDGE, INSTALLER_ENGINE,
         ":(glob)libs/*/pyproject.toml"],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout
    tracked = [path for path in listing.split("\0") if path]
    sizes, composed_refs = compose_bridge(ROOT, tracked)
    found = problems(ROOT, sizes, composed_refs)
    for problem in found:
        print(f"ERROR: {problem}")
    if found:
        return 1
    print(f"check-bridge-release-footprint: OK ({sum(sizes.values())} of {RELEASED_BYTE_BUDGET} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
