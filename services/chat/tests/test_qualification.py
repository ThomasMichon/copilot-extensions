import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol, cast

import pytest

from conftest import pytest_runtest_logreport, run_artifact
from qualification import (
    PARAMETER_COUNTS, ExecutionReport, execution_summary, membership, membership_digest,
)


class TemporaryConfig(Protocol):
    @property
    def _tmp_path_factory(self) -> pytest.TempPathFactory: ...


def original_nodes() -> list[str]:
    return [
        family + (f"[case-{index}]" if count > 1 else "")
        for family, count in PARAMETER_COUNTS.items() for index in range(count)
    ]


def test_membership_is_exact_and_full_retains_every_parameter(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = getattr(request.config, "_chat_membership", None)
    if os.environ.get("AGENT_CHAT_TEST_SUITE"):
        assert report is not None
        path = cast(TemporaryConfig, request.config)._tmp_path_factory.getbasetemp() / "chat-membership.json"
        assert json.loads(path.read_text("utf-8")) == report
        assert not path.with_suffix(".tmp").exists()
    else:
        assert report is None
    monkeypatch.setenv("AGENT_CHAT_TEST_SUITE", "acceptance")
    pytest_runtest_logreport(SimpleNamespace(
        failed=True, nodeid="test_synthetic.py::test_failure", when="call",
        longreprtext="synthetic assertion evidence",
    ))
    assert capsys.readouterr().err == (
        "\nChat failure: test_synthetic.py::test_failure [call]\nsynthetic assertion evidence\n"
    )
    original = original_nodes()
    mapping = membership(original)
    acceptance = {node for node, lane in mapping.items() if lane == "acceptance"}
    full_only = {node for node, lane in mapping.items() if lane == "full-only"}
    assert acceptance and full_only and acceptance.isdisjoint(full_only)
    assert acceptance | full_only == set(original)
    assert membership_digest(mapping) == membership_digest(membership(list(reversed(original))))
    changed = [node.replace("[case-", "[changed-") for node in original]
    assert membership_digest(mapping) != membership_digest(membership(changed))
    assert sum(PARAMETER_COUNTS.values()) == (
        236 + 7 + 18 + 7 + 46 + 3 + 10 + 28 + 6 + 21 + 3 + 1 + 2 + 1 + 8
        + 10 + 4 + 11 + 10 + 9 + 14 + 2 + 6 + 14 + 2 + 8 + 4 + 8 + 2 + 4 + 1 + 7 + 2
    )
    for profile in ("acceptance", "full"):
        selected = {
            node for node, lane in mapping.items() if profile == "full" or lane == "acceptance"
        }
        reports: list[ExecutionReport] = [
            SimpleNamespace(nodeid="tests/" + node, when="call", outcome="passed")
            for node in sorted(selected)
        ]
        assert execution_summary(mapping, profile, reports)["status"] == "complete"
        incomplete: list[ExecutionReport]
        for incomplete in (
            [], reports[:-1], [*reports, reports[0]],
            [*reports, SimpleNamespace(nodeid="foreign", when="call", outcome="passed")],
            [*reports, SimpleNamespace(nodeid=reports[0].nodeid, when="teardown", outcome="failed")],
            [*reports, SimpleNamespace(
                nodeid=reports[0].nodeid, when="setup", outcome="skipped",
            )],
        ):
            assert execution_summary(mapping, profile, incomplete)["status"] == "incomplete"
        xfail = SimpleNamespace(**vars(reports[0]), wasxfail="synthetic")
        assert execution_summary(mapping, profile, [xfail, *reports[1:]])["status"] == "incomplete"
        assert execution_summary({}, profile, [])["status"] == "incomplete"
        for family, windows_status in (
            ("test_client.py::test_posix_uncertain_post_is_private_under_umask_022_without_changing_test_process",
             "complete"),
            ("test_local_endpoint.py::test_local_endpoint_real_unix_client_uses_the_published_host",
             "complete"),
            ("test_setup_distribution.py::test_installed_finite_construction_does_not_retain_fork_callbacks",
             "incomplete"),
        ):
            if family not in selected:
                continue
            platform_reports: list[ExecutionReport] = [
                SimpleNamespace(nodeid=report.nodeid, when="setup", outcome="skipped")
                if report.nodeid == "tests/" + family else report
                for report in reports
            ]
            assert execution_summary(mapping, profile, platform_reports)["status"] == (
                windows_status if os.name == "nt" else "incomplete"
            )
            for platform, expected_status in (("nt", windows_status), ("posix", "incomplete")):
                with monkeypatch.context() as platform_patch:
                    platform_patch.setattr("qualification.os", SimpleNamespace(name=platform))
                    assert execution_summary(mapping, profile, platform_reports)["status"] == expected_status


@pytest.mark.parametrize("change", ["missing", "new", "duplicate", "parameter"])
def test_membership_refuses_missing_unassigned_or_duplicate_nodes(change: str) -> None:
    nodes = original_nodes()
    if change == "missing":
        nodes.pop()
    elif change == "new":
        nodes.append("test_new.py::test_unassigned")
    elif change == "duplicate":
        nodes.append(nodes[0])
    else:
        nodes.remove(next(node for node in nodes if "[" in node))
    with pytest.raises(ValueError):
        membership(nodes)


def test_artifact_helper_preserves_cwd_stdin_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "unselected-source"))
    result = json.loads(run_artifact([
        sys.executable, "-I", "-c",
        "import json,os,sys; from pathlib import Path; "
        "print(json.dumps({'cwd':str(Path.cwd()),'input':sys.stdin.read(),"
        "'pythonpath':'PYTHONPATH' in os.environ}))",
    ], cwd=tmp_path, input_text="fixture input", timeout=20))
    assert result == {"cwd": str(tmp_path), "input": "fixture input", "pythonpath": False}
