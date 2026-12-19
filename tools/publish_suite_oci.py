#!/usr/bin/env python3
"""Build, smoke-test, push, and Ed25519-sign the six governed OCI suite service images."""

from __future__ import annotations

import argparse
import base64
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE_CONFIG = Path("fleet-manager/suite-oci-base.json")

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), check=True, text=True, capture_output=False)


def _load_builder_module(repo_root: Path) -> Any:
    script_path = repo_root / "tools" / "build-suite-oci-release.py"
    spec = importlib.util.spec_from_file_location("build_suite_oci_release", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_signing_key_b64(raw_b64: str) -> bytes:
    """Validate base64 Ed25519 private key before any build or registry write."""
    text = raw_b64.strip()
    if not text:
        raise ValueError("SUITE_RELEASE_SIGNING_KEY is empty or unset")
    try:
        key_bytes = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise ValueError("SUITE_RELEASE_SIGNING_KEY is not valid base64") from exc
    if len(key_bytes) != 32:
        raise ValueError(f"SUITE_RELEASE_SIGNING_KEY must decode to 32 bytes (got {len(key_bytes)})")
    ed_mod: Any = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
    ed_mod.Ed25519PrivateKey.from_private_bytes(key_bytes)
    return key_bytes


def render_release_summary(release_doc: dict[str, Any], lock_doc: dict[str, Any]) -> str:
    """Render Markdown release summary using commit from suite-release.json and hash from lock."""
    lines = [
        f"## Suite OCI Release `{release_doc['release_id']}`",
        "",
        f"- **Git commit:** `{release_doc['git_commit']}`",
        f"- **`suite_release_sha256` (`Fleet.spec.releaseLock`):** `{lock_doc['suite_release_sha256']}`",
        "",
        "| Service | Immutable Image |",
        "|---|---|",
    ]
    for ref, entry in sorted(lock_doc["services"].items()):
        lines.append(f"| `{ref}` | `{entry['image']}` |")
    return "\n".join(lines) + "\n"


def publish_suite_oci(
    *,
    repo_root: Path,
    release_id: str,
    git_commit: str,
    registry: str,
    base_config: Path,
    key_id: str,
    signing_key_b64: str,
    work_dir: Path,
    runner: Runner | None = None,
    capture_runner: Callable[[Sequence[str]], str] | None = None,
    published_at: int | None = None,
) -> dict[str, Any]:
    """Validate key, build/smoke/push all 6 images, sign release + lock, and render summary."""
    # Fail closed on missing/malformed signing key BEFORE touching the container registry.
    priv_bytes = validate_signing_key_b64(signing_key_b64)
    run_cmd = runner or _default_runner
    capture_cmd = capture_runner or (
        lambda cmd: subprocess.check_output(list(cmd), text=True)
    )

    builder = _load_builder_module(repo_root)
    fleet_src = str(repo_root / "fleet-manager" / "src")
    if fleet_src not in sys.path:
        sys.path.insert(0, fleet_src)
    from fleet_manager.suite_release import discover_service_contracts

    default_base, per_service_bases = builder.load_base_images(
        python_base=None,
        base_config=base_config,
    )
    contracts = discover_service_contracts(repo_root)
    digests_dir = work_dir / "digests"
    out_dir = work_dir / "out"
    digests_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    plan = builder.build_oci_commands(
        contracts,
        registry=registry,
        tag=release_id,
        git_commit=git_commit,
        python_base=default_base,
        per_service_bases=per_service_bases,
        engine="podman",
        digest_dir=digests_dir,
    )

    pushed: dict[str, str] = {}
    for svc in plan:
        sid = str(svc["service_id"])
        ref = str(svc["service_ref"])
        target_image = str(svc["target_image"])
        expected_uid = int(contracts[ref]["contract"]["non_root_uid"])

        run_cmd(svc["build_command"])

        # Verify non-root UID and real service ENTRYPOINT under --read-only before pushing.
        uid_out = capture_cmd(
            ["podman", "run", "--rm", "--read-only", "--entrypoint", "id", target_image, "-u"]
        ).strip()
        if int(uid_out) != expected_uid:
            raise RuntimeError(f"{sid}: expected uid {expected_uid}, got {uid_out}")
        run_cmd(["podman", "run", "--rm", "--read-only", target_image, "--help"])

        run_cmd(svc["push_command"])
        digest_file = digests_dir / f"{sid}.digest"
        if not digest_file.is_file():
            raise ValueError(f"missing pushed digestfile for {ref} ({sid}): {digest_file}")
        pushed[ref] = builder.validate_pushed_digest(
            digest_file.read_text(encoding="utf-8"),
            label=f"{ref} ({sid})",
        )

    service_digests = builder.load_verified_pushed_digests(
        contracts=contracts,
        digests_file=None,
        digest_dir=digests_dir,
    )
    release_doc, lock_doc = builder.assemble_suite_release(
        repo_root=repo_root,
        release_id=release_id,
        git_commit=git_commit,
        published_at=int(time.time()) if published_at is None else int(published_at),
        service_digests=service_digests,
        registry=registry,
        key_id=key_id,
        private_key_bytes=priv_bytes,
    )
    if lock_doc is None:
        raise RuntimeError("expected signed release to emit suite-release.lock.json")

    (out_dir / "pushed-digests.json").write_text(
        json.dumps(pushed, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "suite-release.json").write_text(
        json.dumps(release_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "suite-release.lock.json").write_text(
        json.dumps(lock_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    summary_md = render_release_summary(release_doc, lock_doc)
    (out_dir / "summary.md").write_text(summary_md, encoding="utf-8")
    return {
        "pushed_digests": pushed,
        "suite_release": release_doc,
        "suite_release_lock": lock_doc,
        "summary_md": summary_md,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--git-commit", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--base-config", type=Path, default=DEFAULT_BASE_CONFIG)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    base_config = args.base_config if args.base_config.is_absolute() else (repo_root / args.base_config)
    publish_suite_oci(
        repo_root=repo_root,
        release_id=args.release_id,
        git_commit=args.git_commit,
        registry=args.registry,
        base_config=base_config,
        key_id=args.key_id,
        signing_key_b64=os.environ.get("SIGNING_KEY_B64", ""),
        work_dir=args.work_dir.resolve(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
