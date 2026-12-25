from __future__ import annotations

import argparse
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import master_cli
from agent_pull_requests.master_emitter import (
    REVIEWER_ACTIONS_PROTOCOL,
    ReviewerEmitterConfig,
    build_retained_steer_request,
    build_task_spec,
    collect_reviewer_tasks,
    steer_retained_tasks,
)
from agent_pull_requests.master_federation import SCHEMA, MasterUnavailableError
from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL


def _identity(endpoint: str = "https://forge.example") -> dict[str, str]:
    return {
        "namespace": "cache-main",
        "provider": "gitea",
        "endpoint": endpoint,
        "account": "observer",
        "repo": "owner/project",
    }


def _action(number: int = 1, kind: str = "initial_verdict") -> dict[str, Any]:
    return {
        "pr": number,
        "action": kind,
        "reason": "author_create" if kind == "initial_verdict" else "author_update",
        "actor": "reviewer",
        "actor_role": "reviewer",
        "candidate": {"head": "a" * 40, "base": "b" * 40},
        "cause": {"event_id": "evt-1", "since": 100},
        "observed_at": 100,
        "expires_at": 400,
    }


def _page(actions: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "protocol": REVIEWER_ACTIONS_PROTOCOL,
        "identity": _identity(),
        "reviewer": "reviewer",
        "inventory": {"outcome": "complete", "observed_at": 100},
        "cursor": "c" * 64,
        "next_actions": actions,
        "unavailable": [],
        "more": False,
        "next_after": None,
    }
    base.update(overrides)
    return base


class _StubSource:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def next_actions(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((target, dict(payload)))
        return self.pages.pop(0)


def test_collect_reviewer_tasks_pages_base_path_and_steer_helper() -> None:
    cfg = ReviewerEmitterConfig(
        target="project",
        reviewer="reviewer",
        task_label="review-worker",
        dispatch_repo="forge.example/owner/harness-lane",
        max_age_seconds=300,
    )
    with pytest.raises(MasterUnavailableError, match="invalid_dispatch_repo_lane"):
        ReviewerEmitterConfig(
            target="project",
            reviewer="reviewer",
            task_label="review-worker",
            dispatch_repo="harness-lane",
        )
    subpath_id = _identity("https://forge.example/gitea")
    first = _page([_action(1)], identity=subpath_id, more=True, next_after=1)
    second = _page([_action(2)], identity=subpath_id)
    source = _StubSource([first, second])
    tasks, unavailable = collect_reviewer_tasks(source, cfg, clock=lambda: 150)
    assert [json.loads(t["payload_inline"])["pr_number"] for t in tasks] == [1, 2]
    assert unavailable == 0
    assert source.calls[1][1]["cursor"] == first["cursor"]
    assert source.calls[1][1]["after"] == 1
    assert tasks[0]["repo"] == "forge.example/owner/harness-lane"
    assert tasks[0]["target_repo"] == "forge.example/gitea/owner/project"
    assert "evaluator_ref" not in tasks[0]
    assert tasks[0]["labels"] == ["review-worker", "pr-review"]
    assert tasks[0]["supersede_exclusive_key"] is False

    updated = _action(1, "new_verdict")
    updated["candidate"]["head"] = "d" * 40
    newer = build_task_spec(subpath_id, cfg, updated)
    assert newer is not None
    assert newer["dedup_key"] == tasks[0]["dedup_key"] == newer["exclusive_key"]

    # Case-insensitive reviewer names must hash to the identical dedup/exclusive key.
    upper_cfg = ReviewerEmitterConfig(
        target="project",
        reviewer="REVIEWER",
        task_label="review-worker",
        dispatch_repo="forge.example/owner/harness-lane",
        max_age_seconds=300,
    )
    upper_task = build_task_spec(subpath_id, upper_cfg, _action(1))
    assert upper_task is not None
    assert upper_task["dedup_key"] == tasks[0]["dedup_key"]

    # GitHub API endpoint maps to github.com in target_repo while keeping original identity.
    gh_id = {
        "namespace": "cache-main",
        "provider": "github",
        "endpoint": "https://api.github.com",
        "account": "observer",
        "repo": "owner/project",
    }
    gh_task = build_task_spec(gh_id, cfg, _action(1))
    assert gh_task is not None
    assert gh_task["target_repo"] == "github.com/owner/project"
    assert json.loads(gh_task["payload_inline"])["identity"]["endpoint"] == "https://api.github.com"

    # GitHub Enterprise REST /api/v3 suffix is stripped in target_repo while kept in identity.
    ghe_id = {**gh_id, "endpoint": "https://forge.example/api/v3"}
    ghe_task = build_task_spec(ghe_id, cfg, _action(1))
    assert ghe_task is not None
    assert ghe_task["target_repo"] == "forge.example/owner/project"
    assert (
        json.loads(ghe_task["payload_inline"])["identity"]["endpoint"]
        == "https://forge.example/api/v3"
    )

    # Retained/suspended task steering: new head wakes suspended task; same head or hold is no-op.
    retained = {
        "id": "task-1",
        "dedup_key": newer["dedup_key"],
        "status": "suspended",
        "hold_reason": None,
        "steering_revision": "rev-4",
        "updated_at": 1797118800.25,
        "payload_inline": tasks[0]["payload_inline"],
    }
    steer = build_retained_steer_request(newer, retained)
    assert steer is not None
    assert steer["task_id"] == "task-1"
    assert steer["expected_revision"] == "rev-4"
    assert steer["wake"] is True
    assert steer["candidate"]["head"] == "d" * 40
    assert build_retained_steer_request(tasks[0], retained) is None
    assert build_retained_steer_request(newer, {**retained, "hold_reason": "paused"}) is None

    # A->B->A steering compares against the last accepted steer (B) and binds idempotency_key
    # to the last accepted steer ID so returning to A never replays an earlier A receipt.
    steered_b = [{"id": 11, "fields": {"candidate_head": "d" * 40, "candidate_base": "b" * 40}}]
    assert build_retained_steer_request(newer, retained, prior_steers=steered_b) is None
    revert_a = build_retained_steer_request(tasks[0], retained, prior_steers=steered_b)
    assert revert_a is not None
    assert revert_a["candidate"]["head"] == "a" * 40
    # Unchanged-history retry retains exact same idempotency_key; later steer ID produces new key.
    revert_a_retry = build_retained_steer_request(tasks[0], retained, prior_steers=steered_b)
    assert revert_a_retry is not None
    assert revert_a_retry["idempotency_key"] == revert_a["idempotency_key"]
    steered_b2 = [{"id": 15, "fields": {"candidate_head": "d" * 40, "candidate_base": "b" * 40}}]
    revert_a_later = build_retained_steer_request(tasks[0], retained, prior_steers=steered_b2)
    assert revert_a_later is not None
    assert revert_a_later["idempotency_key"] != revert_a["idempotency_key"]

    # Deterministic retry: repeated observation with new observed_at produces identical steer.
    updated_later = {**updated, "observed_at": 180, "expires_at": 480}
    newer_later = build_task_spec(subpath_id, cfg, updated_later)
    assert newer_later is not None
    steer_retry = build_retained_steer_request(newer_later, retained)
    assert steer_retry == steer

    # Batched list + card show + revision-checked steer submit (plus lookup unwrap on 500-cap).
    import subprocess

    dispatch_calls: list[list[str]] = []
    card_json = json.dumps({"task_id": "task-1", "steering_revision": "rev-4", "steers": []})

    def fake_dispatch(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        dispatch_calls.append(list(argv))
        if argv[1] == "list":
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=json.dumps([retained]), stderr="",
            )
        if argv[1:3] == ["card", "show"]:
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=card_json, stderr="",
            )
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps(
                {"task": {"id": "task-1", "updated_at": 1797118800.25}, "wake": None}
            ),
            stderr="",
        )

    steered = steer_retained_tasks(
        [newer, tasks[1]],
        dispatch_command=Path("/usr/bin/agent-dispatch"),
        runner=fake_dispatch,
    )
    assert steered == 1
    assert dispatch_calls[0][1] == "list"
    assert dispatch_calls[1][1:4] == ["card", "show", "task-1"]
    assert dispatch_calls[2][1:4] == ["steer", "submit", "task-1"]
    assert len(dispatch_calls) == 3  # single batched list for both tasks
    assert "--expected-status" in dispatch_calls[2] and "suspended" in dispatch_calls[2]
    assert "--expected-revision" in dispatch_calls[2] and "rev-4" in dispatch_calls[2]
    assert "--idempotency-key" in dispatch_calls[2]

    # Lookup fallback unwraps [task] array when batched list hits the 500-row cap.
    filler = [
        {"id": f"other-{i}", "dedup_key": f"k-{i}", "status": "suspended"} for i in range(500)
    ]
    lookup_calls: list[list[str]] = []

    def fake_truncated(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        lookup_calls.append(list(argv))
        if argv[1] == "list":
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=json.dumps(filler), stderr="",
            )
        if argv[1] == "lookup":
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=json.dumps([retained]), stderr="",
            )
        if argv[1:3] == ["card", "show"]:
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=card_json, stderr="",
            )
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="{}", stderr="")

    assert steer_retained_tasks(
        [newer], dispatch_command=Path("/usr/bin/agent-dispatch"), runner=fake_truncated,
    ) == 1
    assert any(c[1] == "lookup" for c in lookup_calls)

    # TimeoutExpired translates cleanly without leaking arguments or retrying submit.
    def timeout_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(
        MasterUnavailableError, match="retained_reviewer_dispatch_timeout"
    ) as exc_info:
        steer_retained_tasks(
            [newer], dispatch_command=Path("/usr/bin/agent-dispatch"), runner=timeout_runner,
        )
    assert "agent-dispatch" not in str(exc_info.value)

    # Overall deadline & pre-steer freshness recheck both fail closed before mutation.
    clock_vals = iter([100.0, 131.0])
    with pytest.raises(MasterUnavailableError, match="retained_reviewer_steer_timeout"):
        steer_retained_tasks(
            [newer],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            total_timeout_seconds=30.0,
            runner=fake_dispatch,
            monotonic_clock=lambda: next(clock_vals),
        )

    def expired_freshness() -> None:
        raise MasterUnavailableError("feed_expired_before_publication")

    submit_seen = {"count": 0}

    def track_submit(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[1] == "steer":
            submit_seen["count"] += 1
        return fake_dispatch(argv, timeout)

    with pytest.raises(MasterUnavailableError, match="feed_expired_before_publication"):
        steer_retained_tasks(
            [newer],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            runner=track_submit,
            freshness_check=expired_freshness,
        )
    assert submit_seen["count"] == 0

    # Revision drift between list (rev-4) and card show (rev-5) rejects stale unheld row.
    drift_calls: list[list[str]] = []

    def fake_drift(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        drift_calls.append(list(argv))
        if argv[1] == "list":
            return subprocess.CompletedProcess(
                args=argv, returncode=0, stdout=json.dumps([retained]), stderr="",
            )
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"task_id": "task-1", "steering_revision": "rev-5", "steers": []}),
            stderr="",
        )

    assert steer_retained_tasks(
        [newer], dispatch_command=Path("/usr/bin/agent-dispatch"), runner=fake_drift,
    ) == 0
    assert not any(c[1] == "steer" for c in drift_calls)

    # Persistent steer state file avoids per-task card show spawns on subsequent unchanged ticks.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        state_file = Path(td) / "steer-state.json"
        dispatch_calls.clear()
        assert steer_retained_tasks(
            [newer],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            runner=fake_dispatch,
            state_path=state_file,
        ) == 1
        dispatch_calls.clear()
        assert steer_retained_tasks(
            [newer],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            runner=fake_dispatch,
            state_path=state_file,
        ) == 0
        assert len(dispatch_calls) == 1 and dispatch_calls[0][1] == "list"

        # Cache-enabled A->B->A regression: external steer B advances updated_at with same
        # steering_revision, invalidating cached A so returning to A still steers.
        ext_state = Path(td) / "ext-steer-state.json"
        phase = {"step": "initial_a"}

        def fake_aba(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            if argv[1] == "list":
                ts = 1797118800.25 if phase["step"] == "initial_a" else 1797118900.5
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout=json.dumps([{**retained, "updated_at": ts}]),
                    stderr="",
                )
            if argv[1:3] == ["card", "show"]:
                steers = (
                    []
                    if phase["step"] == "initial_a"
                    else [{"fields": {"candidate_head": "d" * 40, "candidate_base": "b" * 40}}]
                )
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout=json.dumps(
                        {"task_id": "task-1", "steering_revision": "rev-4", "steers": steers}
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout=json.dumps({"task": {"id": "task-1", "updated_at": 1797118950.75}}),
                stderr="",
            )

        assert steer_retained_tasks(
            [tasks[0]],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            runner=fake_aba,
            state_path=ext_state,
        ) == 0
        phase["step"] = "after_external_b"
        assert steer_retained_tasks(
            [tasks[0]],
            dispatch_command=Path("/usr/bin/agent-dispatch"),
            runner=fake_aba,
            state_path=ext_state,
        ) == 1


def test_author_rebase_excluded_and_all_unavailable_fails_closed() -> None:
    cfg = ReviewerEmitterConfig(
        target="project",
        reviewer="reviewer",
        task_label="review-worker",
        dispatch_repo="forge.example/owner/harness-lane",
        max_age_seconds=300,
    )
    rebase = {
        **_action(1),
        "action": "rebase",
        "reason": "stale_branch",
        "actor": "author",
        "actor_role": "author",
    }
    tasks, unavailable = collect_reviewer_tasks(
        _StubSource([_page([rebase])]), cfg, clock=lambda: 150,
    )
    assert tasks == [] and unavailable == 0

    with pytest.raises(MasterUnavailableError, match="reviewer_actions_unavailable"):
        collect_reviewer_tasks(
            _StubSource([_page([], unavailable=[{"pr": 2, "reason": "stale"}])]),
            cfg,
            clock=lambda: 150,
        )

    # Current-head reviewed-base-unknown alone is idle (not damaged feed), emitting [].
    idle_tasks, idle_unavail = collect_reviewer_tasks(
        _StubSource([_page([], unavailable=[{"pr": 2, "reason": "reviewed-base-unknown"}])]),
        cfg,
        clock=lambda: 150,
    )
    assert idle_tasks == [] and idle_unavail == 1


@pytest.mark.parametrize("defect", ["cursor", "stale", "expired", "duplicate", "scope"])
def test_fail_closed_on_damaged_pages(defect: str) -> None:
    cfg = ReviewerEmitterConfig(
        target="project",
        reviewer="reviewer",
        task_label="review-worker",
        dispatch_repo="forge.example/owner/harness-lane",
        max_age_seconds=300,
        expected_repo="owner/project",
    )
    first = _page([_action(1)], more=True, next_after=1)
    second = _page([_action(2)])
    if defect == "cursor":
        second["cursor"] = "d" * 64
    elif defect == "stale":
        second["inventory"]["observed_at"] = 0
    elif defect == "expired":
        second["next_actions"][0]["expires_at"] = 399
    elif defect == "duplicate":
        second["next_actions"][0]["pr"] = 1
    else:
        second["identity"] = {**_identity(), "repo": "other/repo"}
    with pytest.raises(MasterUnavailableError):
        collect_reviewer_tasks(_StubSource([first, second]), cfg, clock=lambda: 399)


def test_master_cli_emit_reviewer_end_to_end_and_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    now = int(time.time())
    live_action = _action(7)
    live_action["observed_at"] = now - 5
    live_action["expires_at"] = now + 300
    live_page = _page([live_action], inventory={"outcome": "complete", "observed_at": now - 5})
    repo_key = "e" * 64
    fail_mode = {"fail": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/v1/repositories/project/capabilities":
                self._send(
                    200,
                    {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": "cache-main",
                        "repository_key": repo_key,
                        "target": "project",
                        "identity": _identity(),
                    },
                )
                return
            self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if fail_mode["fail"]:
                self._send(503, {"error": "down"})
                return
            self._send(
                200,
                {
                    "protocol": REPOSITORY_PROTOCOL,
                    "namespace": "cache-main",
                    "repository_key": repo_key,
                    "target": "project",
                    "result": live_page,
                },
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg_path = tmp_path / "master.json"
        cfg_path.write_text(
            json.dumps({"schema": SCHEMA, "version": 1, "url": url}),
            encoding="utf-8",
        )
        os.chmod(cfg_path, 0o600)
        parser = argparse.ArgumentParser()
        master_cli.add_parser(parser.add_subparsers(dest="command", required=True))
        args = parser.parse_args(
            [
                "master",
                "emit-reviewer",
                "--target",
                "project",
                "--reviewer",
                "reviewer",
                "--task-label",
                "review-worker",
                "--dispatch-repo",
                "forge.example/owner/harness-lane",
                "--master-config",
                str(cfg_path),
            ]
        )
        assert master_cli.run_master_command(args) == 0
        out = capsys.readouterr()
        tasks = json.loads(out.out)
        assert len(tasks) == 1
        assert tasks[0]["repo"] == "forge.example/owner/harness-lane"
        assert tasks[0]["target_repo"] == "forge.example/owner/project"
        assert "evaluator_ref" not in tasks[0]
        assert tasks[0]["require_verification"] is True
        assert json.loads(tasks[0]["payload_inline"])["pr_number"] == 7
        assert "tasks=1 unavailable=0" in out.err

        fail_mode["fail"] = True
        assert master_cli.run_master_command(args) == 2
        out_fail = capsys.readouterr()
        assert out_fail.out == ""
        assert out_fail.err == "pr_reviewer_emitter_unavailable\n"

        # Mismatched first-page identity against capabilities fails closed without CLI assertions.
        fail_mode["fail"] = False
        live_page["identity"] = {**_identity(), "repo": "owner/other"}
        assert master_cli.run_master_command(args) == 2
        out_mismatch = capsys.readouterr()
        assert out_mismatch.out == ""
        assert out_mismatch.err == "pr_reviewer_emitter_unavailable\n"

        # Non-string identity fields (e.g. numeric endpoint) fail closed cleanly without traceback.
        live_page["identity"] = {**_identity(), "endpoint": 123}
        assert master_cli.run_master_command(args) == 2
        out_bad_type = capsys.readouterr()
        assert out_bad_type.out == ""
        assert out_bad_type.err == "pr_reviewer_emitter_unavailable\n"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_master_emitter_supports_azure_devops_and_spaced_project_names() -> None:
    ado_id = {
        "namespace": "cache-main",
        "provider": "azure-devops",
        "endpoint": "https://contoso.visualstudio.com",
        "account": "observer",
        "repo": "My Project/My.Repo",
    }
    reviewer_uuid = "00000000-0000-4000-8000-000000000001"
    # Azure DevOps emitter must require explicit endpoint and expected_repo pins.
    with pytest.raises(MasterUnavailableError, match="invalid_emitter_scope"):
        ReviewerEmitterConfig(
            target="ado-sample",
            reviewer=reviewer_uuid,
            task_label="review-ado-sample",
            dispatch_repo="contoso.visualstudio.com/My Project/_git/My.Repo",
            expected_provider="azure-devops",
        )
    cfg = ReviewerEmitterConfig(
        target="ado-sample",
        reviewer=reviewer_uuid,
        task_label="review-ado-sample",
        dispatch_repo="contoso.visualstudio.com/My Project/_git/My.Repo",
        expected_provider="azure-devops",
        expected_endpoint="https://contoso.visualstudio.com",
        expected_repo="My Project/My.Repo",
        max_age_seconds=300,
    )
    act = {**_action(99), "actor": reviewer_uuid}
    page = {**_page([act], identity=ado_id), "reviewer": reviewer_uuid}
    tasks, unavail = collect_reviewer_tasks(_StubSource([page]), cfg, clock=lambda: 150)
    assert unavail == 0 and len(tasks) == 1
    assert tasks[0]["repo"] == "contoso.visualstudio.com/My Project/_git/My.Repo"
    assert tasks[0]["target_repo"] == "contoso.visualstudio.com/My Project/_git/My.Repo"
    payload = json.loads(tasks[0]["payload_inline"])
    assert payload["identity"]["provider"] == "azure-devops"
    assert payload["identity"]["repo"] == "My Project/My.Repo"

    # dev.azure.com/<org> preserves the org prefix and inserts /_git/.
    dev_id = {**ado_id, "endpoint": "https://dev.azure.com/contoso"}
    dev_cfg = ReviewerEmitterConfig(
        target="ado-sample",
        reviewer=reviewer_uuid,
        task_label="review-ado-sample",
        dispatch_repo="dev.azure.com/contoso/My Project/_git/My.Repo",
        expected_provider="azure-devops",
        expected_endpoint="https://dev.azure.com/contoso",
        expected_repo="My Project/My.Repo",
        max_age_seconds=300,
    )
    dev_task = build_task_spec(dev_id, dev_cfg, act)
    assert dev_task is not None
    assert dev_task["target_repo"] == "dev.azure.com/contoso/My Project/_git/My.Repo"

    # CLI parser accepts --provider azure-devops.
    parser = argparse.ArgumentParser()
    master_cli.add_parser(parser.add_subparsers(dest="command", required=True))
    parsed = parser.parse_args(
        [
            "master",
            "emit-reviewer",
            "--target",
            "ado-sample",
            "--reviewer",
            reviewer_uuid,
            "--task-label",
            "review-ado-sample",
            "--dispatch-repo",
            "contoso.visualstudio.com/My Project/_git/My.Repo",
            "--provider",
            "azure-devops",
            "--endpoint",
            "https://contoso.visualstudio.com",
            "--repo",
            "My Project/My.Repo",
        ]
    )
    assert parsed.provider == "azure-devops"

