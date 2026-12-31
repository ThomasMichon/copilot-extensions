"""Native wire foundation never upgrades unbound data into launch authority."""

import copy
import json
from typing import Any

import pytest

from agent_remote_driver.native_preferences import read_native_receipt
from agent_remote_driver.session_preferences import validate_receipt


def native(platform: str = "windows", mode: str = "defaults") -> dict[str, Any]:
    space: dict[str, Any] = dict(home="a" * 64, settings="b" * 64, cwd="c" * 64)
    space.update(user="d" * 64) if platform == "windows" else space.update(
        uid=1000, namespace="d" * 64,
    )
    return {
        "version": 3, "child_pid": 123, "status": "resolved",
        "values": {"model": "target-model", "reasoning_effort": "medium"},
        "sources": {"model": "target-settings", "reasoning_effort": "target-settings"},
        "authority": {
            "kind": "native-preference-v1", "platform": platform, "mode": mode,
            "digest": "e" * 64, "target": "f" * 64, "start": "123456", "space": space,
        },
    }


def read(
    receipt: dict[str, Any], expected: dict[str, Any] | None = None, pid: int = 123,
) -> dict[str, Any] | None:
    return read_native_receipt(
        json.dumps(receipt).encode(), child_pid=pid,
        expected_authority=expected if expected is not None else native()["authority"],
    )


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_wire_receipt_requires_complete_launch_binding_and_stays_unwired(platform: str) -> None:
    receipt = native(platform)
    expected = copy.deepcopy(receipt["authority"])
    assert read(receipt, expected) == receipt
    assert validate_receipt(receipt, 123) is None
    assert read(receipt, expected, pid=124) is None
    expected["target"] = "0" * 64
    assert read(receipt, expected) is None


@pytest.mark.parametrize("path,value", [
    (("version",), True), (("version",), 2), (("child_pid",), True),
    (("status",), "unsupported"), (("provider_selected",), 1),
    (("reason",), "private path"), (("extra",), "field"),
    (("values", "secret"), "no"), (("sources", "model"), "caller-settings"),
    (("values", "model"), ""), (("values", "reasoning_effort"), None),
    (("authority", "kind"), "wrapper-v1"), (("authority", "platform"), "darwin"),
    (("authority", "mode"), "other"), (("authority", "digest"), "short"),
    (("authority", "target"), "0" * 64), (("authority", "start"), "123457"),
    (("authority", "space", "settings"), "0" * 64),
    (("authority", "space", "home"), "0" * 64),
    (("authority", "space", "cwd"), "0" * 64),
    (("authority", "space", "user"), "0" * 64),
    (("authority", "space", "uid"), 1000),
])
def test_changed_or_malformed_wire_evidence_refuses(path: tuple[str, ...], value: Any) -> None:
    receipt = native()
    cursor = receipt
    for key in path[:-1]:
        cursor = cursor[key]
    cursor[path[-1]] = value
    assert read(receipt) is None


@pytest.mark.parametrize("uid", [True, -1, 2**32, "1000"])
def test_linux_identity_schema_is_strict_even_with_matching_expected_data(uid: Any) -> None:
    receipt = native("linux")
    receipt["authority"]["space"]["uid"] = uid
    assert read(receipt, receipt["authority"]) is None


@pytest.mark.parametrize("payload", [
    b"{}", b"[]", b"\xff", b'{"version":3,"version":3}',
    b"[" * 1500 + b"]" * 1500, b" " * 4097,
])
def test_untrusted_raw_frames_refuse_without_throwing(payload: bytes) -> None:
    assert read_native_receipt(
        payload, child_pid=123, expected_authority=native()["authority"],
    ) is None


def test_duplicate_nested_fields_and_oversized_valid_json_refuse() -> None:
    receipt = native()
    raw = json.dumps(receipt).replace('"model": "target-model"', '"model":"a","model":"b"')
    assert read_native_receipt(
        raw.encode(), child_pid=123, expected_authority=receipt["authority"],
    ) is None
    receipt["values"]["model"] = "x" * 4096
    assert read(receipt) is None


def test_missing_defaults_are_not_silently_replaced_but_selection_can_be_preserved() -> None:
    receipt = native()
    receipt.update(status="missing", values={}, sources={})
    assert read(receipt) is None
    receipt["authority"]["mode"] = "selection"
    assert read(receipt, receipt["authority"]) == receipt


def test_intentional_provider_and_explicit_profile_survive_missing_defaults() -> None:
    receipt = native()
    receipt.update(status="missing", values={}, sources={}, provider_selected=True)
    assert read(receipt) == receipt
    receipt.pop("provider_selected")
    receipt["values"] = {"model": "profile-model"}
    receipt["sources"] = {"model": "launch-profile"}
    assert read(receipt) == receipt
