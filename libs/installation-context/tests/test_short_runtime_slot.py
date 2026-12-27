"""Short runtime slots retain the complete native ownership validation."""

import hashlib
import importlib
import json
from pathlib import Path

import pytest

from test_snapshot_provenance import _load_python_module, _receipt_layout, _stamp_with_python


def test_installation_context_wheel_declares_dynamic_binding_reader() -> None:
    source = Path(__file__).resolve().parents[1]
    with (source / "pyproject.toml").open("rb") as stream:
        manifest = importlib.import_module("tomllib").load(stream)
    modules = manifest["tool"]["setuptools"]["py-modules"]
    assert "_installation_slot_binding" in modules
    assert (source / "_installation_slot_binding.py").is_file()


@pytest.mark.parametrize("layout_kind", [
    "legacy", "short", "wrong_root", "collision",
    "complete", "completion_wrong_root", "completion_wrong_owner_hash",
])
def test_read_runtime_slot_ownership(tmp_path: Path, layout_kind: str) -> None:
    layout = _receipt_layout(tmp_path)
    snapshot = _stamp_with_python(layout)
    module = _load_python_module()
    versions = Path(layout["plugin_root"]) / "versions"
    version = "3.4.5"
    name = version if layout_kind == "legacy" else "~s-" + hashlib.sha256(version.encode("ascii")).hexdigest()[:24]
    short_or_legacy = versions / name
    short_or_legacy.mkdir(parents=True)
    receipt = short_or_legacy / module.RUNTIME_SLOT_OWNERSHIP_FILE
    validated = module.validate_context_receipt(
        layout["install"], layout["durable"],
        expected_marketplace_id=layout["marketplace_id"],
        expected_plugin_id=layout["plugin_id"],
        environment={},
    )
    ownership = module._runtime_slot_ownership_value(
        validated, snapshot, version, short_or_legacy,
        created_at="2026-01-01T00:00:00Z",
    )
    if layout_kind == "wrong_root":
        ownership["runtime"]["root"] = str(versions / version)
    if layout_kind == "collision":
        (versions / version).mkdir()
    receipt.write_text(json.dumps(ownership), encoding="utf-8")
    args = {
        "context": layout["install"], "expected_marketplace_id": layout["marketplace_id"],
        "expected_plugin_id": layout["plugin_id"], "snapshot_id": "1.0.0", "runtime_version": version,
        "expected_payload_root": layout["payload"], "expected_payload_version": "1.0.0",
        "durable_home": layout["durable"], "environment": {},
    }
    if layout_kind in ("wrong_root", "collision"):
        with pytest.raises(module.InstallationContextError, match="short runtime slot"):
            module.validate_runtime_slot_ownership(**args)
    else:
        result = module.validate_runtime_slot_ownership(**args)
        assert result["runtimeVersion"] == version
        assert Path(result["slotRoot"]) == short_or_legacy
        assert result["activated"] is False
        if layout_kind.startswith("complete") or layout_kind.startswith("completion"):
            digest = module._snapshot_content_sha256(Path(snapshot["snapshotRoot"]))
            build_path = short_or_legacy / module.BUILD_COMPLETION_FILE
            build_value = {
                "version": version, "payload_hash": digest, "pid": 42,
                "completed_at": "2026-01-02T00:00:00Z",
            }
            build_path.write_text(json.dumps(build_value), encoding="utf-8")
            build = {
                "path": str(build_path), "payloadSha256": digest, "pid": 42,
                "receiptSha256": hashlib.sha256(build_path.read_bytes()).hexdigest(),
                "completedAt": build_value["completed_at"],
            }
            completion = module._runtime_slot_completion_value(
                validated, snapshot, result, build, version, short_or_legacy, digest,
            )
            if layout_kind == "completion_wrong_root":
                completion["runtime"]["root"] = str(versions / version)
            if layout_kind == "completion_wrong_owner_hash":
                completion["ownership"]["sha256"] = "0" * 64
            completion_path = short_or_legacy / module.RUNTIME_SLOT_COMPLETION_FILE
            completion_path.write_text(json.dumps(completion), encoding="utf-8")
            before = completion_path.read_bytes()
            if layout_kind == "complete":
                completed = module.validate_runtime_slot_completion(**args)
                assert completed["reason"] == "runtime-slot-completion-valid"
                assert completed["slotRoot"] == str(short_or_legacy)
                assert completed["activated"] is False and completed["operative"] is False
                with pytest.raises(
                    module.InstallationContextError,
                    match="Runtime slot must be an existing directory",
                ):
                    module.cutover_runtime_slot(
                        **args,
                        expected_namespace_generation=1,
                        expected_install_generation=2,
                        expect_current_absent=True,
                    )
            else:
                with pytest.raises(module.InstallationContextError, match="does not match the validated"):
                    module.validate_runtime_slot_completion(**args)
            assert completion_path.read_bytes() == before
    assert not (Path(layout["plugin_root"]) / "current-version").exists()
    assert not (Path(layout["plugin_root"]) / "last-known-good").exists()
    assert not (Path(layout["plugin_root"]) / "installation-activation.json").exists()
