"""Exercise retained custody recovery against real Git checkouts and ledgers."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_worktrees import (
    __main__ as cli, claim_handoffs, claim_history, claims_cli, config as cfg,
    creation_requests, execution_spaces, finalize_cli, orphaned_owner_repair,
    receiving_allocation, retained_custody_recovery as recovery,
    session_liveness, sessions, state_root, tracking, worktree_identity,
)
from pr_test_helpers import _git

pytestmark = pytest.mark.usefixtures("git_only_mux")

_HOST = "example-host"
_PROJECT = "child-proj"
_CHILD = f"{_HOST}/{_PROJECT}/retained-child"
_PARENT = f"{_HOST}/{_PROJECT}/original-parent"
_STAMP = "2026-01-01T00:00:00+00:00"
_infer_from_cwd = worktree_identity._infer_worktree_id_from_cwd


@dataclass(frozen=True)
class _Ledgers:
    anchor: Path
    child: Path
    parent: Path
    recipient: Path
    checkout: Path
    recipient_checkout: Path
    recipient_ref: str

    def snapshots(self) -> dict[Path, bytes | None]:
        return {
            path: path.read_bytes() if path.exists() else None
            for path in (self.child, self.parent, self.recipient)
        }


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _edit(path: Path, **changes: object) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.update(changes)
    _write(path, data)


def _edge(**changes: object) -> dict[str, Any]:
    return {
        "kind": "worktree", "ref": _CHILD, "state": "released",
        "created_at": _STAMP, "note": "previous owner released custody", **changes,
    }


def _controller(ref: str) -> dict[str, object]:
    return {
        "kind": "worktree", "source": "owner-ref", "controller_ref": ref,
        "state": "active", "created_at": _STAMP, "relation_revision": 1,
    }


def _commit(path: Path, message: str) -> None:
    _git("-c", "user.name=Example", "-c", "user.email=example@example.com",
         "commit", "-m", message, cwd=path)


@pytest.fixture
def ledgers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> _Ledgers:
    recipient_project, session = getattr(request, "param", (_PROJECT, ""))
    monkeypatch.setattr(cfg.socket, "gethostname", lambda: _HOST)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", _PROJECT)
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id_from_cwd", _infer_from_cwd)
    monkeypatch.setattr(sessions, "mux_status_many", lambda _ids, **_options: {})
    platform = cfg.detect_platform()

    def project(name: str) -> tuple[Path, Path, Path]:
        area = tmp_path / name
        anchor, checkout_root = area / "anchor", area / "checkouts"
        anchor.mkdir(parents=True)
        _git("init", "--template=", "-b", "main", cwd=anchor)
        (anchor / "tracked.txt").write_text("base\n", encoding="utf-8")
        _git("add", "tracked.txt", cwd=anchor)
        _commit(anchor, "base")
        _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=anchor)
        state = cfg.project_dir(name)
        records = state / "worktrees"
        records.mkdir(parents=True)
        _write(state / "config.yaml", {
            "repo_name": name, "machine": _HOST,
            "repos": {name: {
                "anchor": str(anchor), "worktree_root": str(checkout_root),
                "default_branch": "main",
            }},
        })
        return anchor, checkout_root, records

    def record(
        repo: str, worktree_id: str, paths: tuple[Path, Path, Path],
        *, status: str = "active", **fields: object,
    ) -> tuple[Path, Path]:
        anchor, root, records = paths
        checkout = root / worktree_id
        branch = f"worktree/{worktree_id}"
        if status != "finalized":
            _git("worktree", "add", "-b", branch, str(checkout), cwd=anchor)
        ledger = records / f"{worktree_id}.yaml"
        _write(ledger, {
            "worktree_id": worktree_id, "branch": branch, "worktree_path": str(checkout),
            "repo": repo, "machine": _HOST, "platform": platform,
            "machine_identity_version": 1, "environment": platform, "execution_machine": _HOST,
            "creation_nonce": f"example-{worktree_id}", "created_at": _STAMP,
            "status": status, "sessions": [], "resources": [], **fields,
        })
        return ledger, checkout

    child_project = project(_PROJECT)
    recipient_paths = child_project if recipient_project == _PROJECT else project(recipient_project)
    if session:
        session_dir = tmp_path / "session-state"
        (session_dir / session).mkdir(parents=True)
        monkeypatch.setattr(sessions, "_session_state_dir", lambda: session_dir)
    owner = f"{_PARENT}#{session}" if session else _PARENT
    child, checkout = record(
        _PROJECT, "retained-child", child_project, owner_ref=owner,
        controller_revision=1, controllers=[_controller(owner)],
    )
    parent, _ = record(
        _PROJECT, "original-parent", child_project, status="finalized", resources=[_edge()],
    )
    recipient, recipient_checkout = record(recipient_project, "new-owner", recipient_paths)
    return _Ledgers(
        child_project[0], child, parent, recipient, checkout, recipient_checkout,
        f"{_HOST}/{recipient_project}/new-owner",
    )


def _run(*options: str, child_ref: str = _CHILD) -> int:
    args = cli.build_parser().parse_args(["claims", "recover-custody", child_ref, "--json", *options])
    return claims_cli.cmd_claims(args)


@pytest.mark.parametrize(("ledgers", "selector"), [
    ((_PROJECT, ""), ()),
    ((_PROJECT, ""), ("--worktree-id", "new-owner")),
    (("recipient-proj", "legacy-session"), ("--owner-ref", f"{_HOST}/recipient-proj/new-owner")),
], indirect=["ledgers"])
def test_recovers_custody_without_touching_checkout_or_original_parent(
    ledgers: _Ledgers, selector: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    child = ledgers.checkout
    tracked = child / "tracked.txt"
    tracked.write_text("unlanded commit\n", encoding="utf-8")
    _git("add", "tracked.txt", cwd=child)
    _commit(child, "unlanded")
    tracked.write_text("dirty tracked file\n", encoding="utf-8")
    untracked = child / "untracked.txt"
    untracked.write_text("keep this too\n", encoding="utf-8")

    def git_state() -> tuple[str, str, str, bytes, bytes]:
        return (
            _git("rev-parse", "HEAD", cwd=child), _git("branch", "--show-current", cwd=child),
            _git("--no-optional-locks", "status", "--porcelain", cwd=child),
            tracked.read_bytes(), untracked.read_bytes(),
        )

    saved_git = git_state()
    assert saved_git[0] != _git("rev-parse", "main", cwd=ledgers.anchor)
    stored_owner = tracking.load_record(ledgers.child).owner_ref
    with pytest.raises(claim_handoffs.ClaimHandoffError, match="only active finalize-blocking"):
        claim_handoffs.offer(_PARENT, ledgers.recipient_ref, [_CHILD], machine=_HOST)
    with pytest.raises(orphaned_owner_repair.OrphanedOwnerRefused, match="present"):
        orphaned_owner_repair.prove("retained-child")
    if not selector:
        monkeypatch.chdir(ledgers.recipient_checkout)
    before = ledgers.snapshots()
    files_before = set(ledgers.child.parent.iterdir()) | set(ledgers.recipient.parent.iterdir())
    assert _run(*selector) == 0
    preview = json.loads(capfd.readouterr().out)
    assert preview["schema"] == "agent-worktrees.retained-custody-recovery"
    assert preview["version"] == 1
    assert preview["mode"] == "preview" and preview["eligible"] and not preview["applied"]
    assert not preview["cleanup_authorized"] and preview["error"] is None
    assert preview["child"] == {
        "ref": _CHILD, "project": _PROJECT, "worktree_id": "retained-child",
        "status": "active", "creation_nonce": "example-retained-child", "owner_ref": stored_owner,
        "checkout_path": str(child), "branch": "worktree/retained-child",
    }
    assert preview["original_parent"]["ref"] == _PARENT
    assert preview["original_parent"]["status"] == "finalized"
    assert preview["released_edge"] == _edge()
    assert preview["recipient"]["ref"] == ledgers.recipient_ref
    assert before == ledgers.snapshots() and saved_git == git_state()
    assert files_before == set(ledgers.child.parent.iterdir()) | set(ledgers.recipient.parent.iterdir())
    assert not claim_history.history_for_ref(_CHILD)

    assert _run(*selector, "--apply") == 0
    result = json.loads(capfd.readouterr().out)
    assert result["mode"] == "apply" and result["eligible"] and result["applied"]
    assert not result["cleanup_authorized"]
    assert ledgers.parent.read_bytes() == before[ledgers.parent]
    recipient = tracking.load_record(ledgers.recipient)
    claim, = recipient.resources
    assert (claim.kind, claim.ref, claim.state) == ("worktree", _CHILD, "active")
    assert claim.note == f"custody recovered from finalized parent {_PARENT} (released edge)"
    assert result["transfer_claim"] == claim.to_public_dict()
    recovered = tracking.load_record(ledgers.child)
    assert recovered.owner_ref == ledgers.recipient_ref == result["child"]["owner_ref"]
    ended, = recovered.controllers
    assert ended.state == "ended" and ended.ended_at
    assert ended.controller_ref == stored_owner and recovered.controller_revision == 2
    execution_spaces.require_record_mutation(recovered, execution_spaces.project_record_config(recovered))
    assert claim_history.history_for_ref(_CHILD) == []
    assert saved_git == git_state()

    applied = ledgers.snapshots()
    for flags in ((), ("--apply",)):
        assert _run(*selector, *flags) == 1
        assert not json.loads(capfd.readouterr().out)["applied"]
    assert applied == ledgers.snapshots()

    _git("restore", "tracked.txt", cwd=child)
    untracked.unlink()
    monkeypatch.chdir(ledgers.anchor)
    args = cli.build_parser().parse_args(["finalize", "retained-child", "--json"])
    assert finalize_cli.cmd_finalize(args) == 1
    refusal = capfd.readouterr()
    assert not json.loads(refusal.out)["success"]
    assert "unmerged" in refusal.err.lower()
    assert child.is_dir() and _git("rev-parse", "HEAD", cwd=child) == saved_git[0]


@pytest.mark.parametrize(("role", "changes", "message"), [
    *[("parent", {"status": state}, "must be finalized") for state in (
        "active", "archived", "finalizing", "orphaned", "complete",
    )],
    *[("parent", {"resources": [_edge(state=state)]}, "released worktree claim") for state in (
        "active", "at-rest", "abandoned",
    )],
    ("parent", {"resources": []}, "exactly one claim"),
    ("parent", {"resources": [_edge(), _edge(ref="retained-child")]}, "exactly one claim"),
    ("parent", {"resources": [_edge(ref="retained-child")]}, "qualified released"),
    ("parent", {"resources": [_edge(ref="other-host/child-proj/retained-child")]}, "qualified released"),
    ("parent", {"resources": [_edge(kind="pr")]}, "released worktree claim"),
    ("parent", {"resources": [_edge(handoff_bundle="reserved")]}, "unreserved"),
    ("parent", {"resources": [_edge(producer={})]}, "opaque claim|unreserved"),
    ("parent", {"resources": [_edge(), _edge(ref="unrelated", metadata_opaque=True)]}, "opaque claim"),
    *[("recipient", {"status": state}, "recipient must be an active") for state in (
        "finalized", "archived", "orphaned", "finalizing",
    )],
    ("recipient", {"pair_role": "knowledge"}, "not a knowledge sibling"),
    ("recipient", {"resources": [_edge(ref="retained-child")]}, "already has a claim"),
    ("recipient", {"resources": [_edge(ref="unrelated", metadata_opaque=True)]}, "opaque claim"),
    *[("child", {"status": state}, "must be unfinalized") for state in (
        "finalized", "archived", "finalizing", "orphaned",
    )],
    ("child", {"pair_id": "example-pair"}, "belongs to a worktree pair"),
    ("child", {"receiving_allocation": {}}, "has a receiving allocation"),
    ("child", {"controllers": [_controller(f"{_HOST}/{_PROJECT}/third-party")]}, "active controller"),
    ("child", {"controllers": ["unsupported"]}, "controller metadata is opaque"),
])
def test_refuses_incomplete_or_unsafe_tracking_evidence(
    ledgers: _Ledgers, role: str, changes: dict[str, Any], message: str,
) -> None:
    _edit(getattr(ledgers, role), **changes)
    _assert_refused(ledgers, message)


def _assert_refused(ledgers: _Ledgers, message: str, *, recipient_ref: str = "") -> None:
    before = ledgers.snapshots()
    for operation in (recovery.preview, recovery.apply):
        with pytest.raises(recovery.CustodyRecoveryError, match=message):
            operation(_CHILD, recipient_ref=recipient_ref or ledgers.recipient_ref)
    assert before == ledgers.snapshots()


@pytest.mark.parametrize("missing", ["parent", "checkout", "linked-marker"])
def test_requires_existing_parent_and_real_linked_checkout(ledgers: _Ledgers, missing: str) -> None:
    if missing == "parent":
        ledgers.parent.unlink()
        _assert_refused(ledgers, "original parent tracking record is missing")
    elif missing == "checkout":
        _git("worktree", "remove", str(ledgers.checkout), cwd=ledgers.anchor)
        _assert_refused(ledgers, "no proven local managed Git checkout")
    else:
        (ledgers.checkout / ".git").unlink()
        _assert_refused(ledgers, "no proven local managed Git checkout")


@pytest.mark.parametrize("recipient_ref", [_CHILD, _PARENT])
def test_refuses_recovery_to_an_existing_actor(ledgers: _Ledgers, recipient_ref: str) -> None:
    _assert_refused(ledgers, "must be different", recipient_ref=recipient_ref)


def test_refuses_live_original_parent(ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sessions, "mux_status_many",
        lambda _ids, **_options: {"original-parent": sessions.MuxInfo(exists=True)},
    )
    _assert_refused(ledgers, "original parent has live sessions")


def test_refuses_a_released_edge_with_a_pending_handoff(ledgers: _Ledgers) -> None:
    path = claim_handoffs.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    bundle = claim_handoffs.ClaimBundle(
        "example-bundle", "offered", _PARENT, ledgers.recipient_ref,
        (_edge(state="active"),), _STAMP, _STAMP,
    )
    _write(path, {"version": claim_handoffs.REGISTRY_VERSION, "bundles": [bundle.to_dict()]})
    before = path.read_bytes()
    _assert_refused(ledgers, "referenced by an active handoff bundle")
    assert path.read_bytes() == before


def test_apply_requires_coordination_readiness_but_preview_does_not(ledgers: _Ledgers) -> None:
    config = cfg.project_dir(_PROJECT) / "config.yaml"
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["repos"][_PROJECT]["requires_external_state_root"] = True
    _write(config, data)
    before = ledgers.snapshots()
    assert recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)["eligible"]
    with pytest.raises(recovery.CustodyRecoveryError, match="requires a bound knowledge repository"):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert before == ledgers.snapshots()


@pytest.mark.parametrize("changed", ["child", "parent", "recipient"])
def test_rechecks_all_snapshots_under_record_locks(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    before = ledgers.snapshots()
    changed_path: Path = getattr(ledgers, changed)

    class RacingLock(tracking._RecordLock):
        def __enter__(self) -> tracking._RecordLock:
            held = super().__enter__()
            if self._yaml_path == changed_path:
                _edit(changed_path, summary="concurrent edit")
            return held

    monkeypatch.setattr(tracking, "_RecordLock", RacingLock)
    with pytest.raises(recovery.CustodyRecoveryError, match="tracking record changed; inspect again"):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    after = ledgers.snapshots()
    assert [path for path, content in before.items() if content != after[path]] == [changed_path]


@pytest.mark.parametrize(("child_ref", "options", "message"), [
    ("retained-child", (), "exact machine/project/worktree_id"),
    (f"{_CHILD}#", (), "exact machine/project/worktree_id"),
    (f"{_CHILD}/extra", (), "exact machine/project/worktree_id"),
    (_CHILD, ("--dry-run", "--apply"), "preview by default"),
    (_CHILD, ("--worktree-id", "new-owner", "--owner-ref", _PARENT), "not both"),
    (_CHILD, ("--owner-ref", "new-owner"), "exact machine/project/worktree_id"),
])
def test_cli_refuses_invalid_syntax_without_writes(
    ledgers: _Ledgers, capfd: pytest.CaptureFixture[str], child_ref: str,
    options: tuple[str, ...], message: str,
) -> None:
    before = ledgers.snapshots()
    selector = () if "--owner-ref" in options else ("--worktree-id", "new-owner")
    assert _run(*options, *selector, child_ref=child_ref) != 0
    assert message in json.loads(capfd.readouterr().out)["error"]
    assert before == ledgers.snapshots()


def test_child_save_failure_rolls_back_recipient_claim(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = ledgers.snapshots()
    original_save = tracking.save_record

    def failing_save(record: tracking.WorktreeRecord, path: Path | None = None, **kwargs: Any) -> None:
        if path is not None and path.resolve() == ledgers.child.resolve():
            raise OSError("simulated child write failure")
        original_save(record, path, **kwargs)

    monkeypatch.setattr(tracking, "save_record", failing_save)
    with pytest.raises(recovery.CustodyRecoveryError, match="simulated child write failure"):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert ledgers.snapshots() == before
    assert tracking.load_record(ledgers.recipient).resources == []
    assert tracking.load_record(ledgers.child).owner_ref == _PARENT


@pytest.mark.parametrize("state", ["live", "unknown"])
def test_refuses_live_or_unknown_controller_session_outside_parent_record(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    session_owner = f"{_PARENT}#ctrl-sess-1"
    _edit(
        ledgers.child, owner_ref=session_owner,
        controllers=[_controller(session_owner)],
    )
    before = ledgers.snapshots()
    monkeypatch.setattr(session_liveness, "session_liveness", lambda sid, **_kw: state)
    with pytest.raises(recovery.CustodyRecoveryError, match="still live|cannot be proven inactive"):
        recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert ledgers.snapshots() == before


def test_resumes_interrupted_transfer_after_recipient_save_crash(
    ledgers: _Ledgers,
) -> None:
    _edit(
        ledgers.recipient,
        resources=[{
            "kind": "worktree", "ref": _CHILD, "state": "active",
            "created_at": _STAMP,
            "note": f"custody recovered from finalized parent {_PARENT} (released edge)",
        }],
    )
    parent_before = ledgers.parent.read_bytes()
    preview = recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert preview["eligible"] and not preview["applied"]
    applied = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert applied["applied"] and not applied["cleanup_authorized"]
    assert ledgers.parent.read_bytes() == parent_before
    recipient_claims = tracking.load_record(ledgers.recipient).resources
    assert len(recipient_claims) == 1 and recipient_claims[0].ref == _CHILD
    assert tracking.load_record(ledgers.child).owner_ref == ledgers.recipient_ref


def test_selector_free_preview_refuses_untracked_checkout_without_auto_adoption(
    ledgers: _Ledgers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    untracked_wt = tmp_path / _PROJECT / "checkouts" / "untracked-wt"
    _git("worktree", "add", "-b", "worktree/untracked-wt", str(untracked_wt), cwd=ledgers.anchor)
    monkeypatch.chdir(untracked_wt)
    records_dir = ledgers.child.parent
    files_before = set(records_dir.iterdir())
    before = ledgers.snapshots()
    assert _run() == 1
    out = json.loads(capfd.readouterr().out)
    assert not out["eligible"] and "not a tracked worktree" in out["error"]
    assert set(records_dir.iterdir()) == files_before
    assert ledgers.snapshots() == before


def test_admits_active_recipient_owned_by_active_parent(
    ledgers: _Ledgers, tmp_path: Path,
) -> None:
    grandparent_checkout = tmp_path / _PROJECT / "checkouts" / "grandparent"
    _git("worktree", "add", "-b", "worktree/grandparent", str(grandparent_checkout), cwd=ledgers.anchor)
    grandparent_path = ledgers.child.parent / "grandparent.yaml"
    grandparent_ref = f"{_HOST}/{_PROJECT}/grandparent"
    _write(grandparent_path, {
        "worktree_id": "grandparent", "branch": "worktree/grandparent",
        "worktree_path": str(grandparent_checkout), "repo": _PROJECT,
        "machine": _HOST, "platform": cfg.detect_platform(),
        "machine_identity_version": 1, "environment": cfg.detect_platform(),
        "execution_machine": _HOST, "creation_nonce": "example-grandparent",
        "created_at": _STAMP, "status": "active", "sessions": [],
        "resources": [{
            "kind": "worktree", "ref": ledgers.recipient_ref, "state": "active",
            "created_at": _STAMP, "note": "active child",
        }],
    })
    _edit(ledgers.recipient, owner_ref=grandparent_ref)
    preview = recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert preview["eligible"]
    result = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert result["applied"] and tracking.load_record(ledgers.child).owner_ref == ledgers.recipient_ref


def test_unrelated_creation_journal_does_not_block_recovery(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = ledgers.child.parent.parent / "workspace-creation.sqlite3"
    conn = creation_requests._connection(journal)
    try:
        conn.execute(
            "INSERT INTO creations (key_digest, version, facts, status, worktree) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "unrelated-digest",
                creation_requests.SCHEMA_VERSION,
                json.dumps({}),
                "completed",
                json.dumps({"id": "unrelated-worktree", "creation_nonce": "other-nonce"}),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    # Ensure recovery never calls the Windows-only locked has_retained_receiving_operation path.
    monkeypatch.setattr(
        receiving_allocation, "has_retained_receiving_operation",
        lambda *_a, **_kw: pytest.fail("must use orphan_retains_receiving_operation"),
    )
    child_record = tracking.load_record(ledgers.child)
    # Exercise the POSIX stable-snapshot branch directly without mutating global os.name.
    assert receiving_allocation._classify_retained_receiving_operation(
        child_record, ledgers.child.parent, require_parent=False,
    ) is False
    preview = recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert preview["eligible"]
    result = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert result["applied"]


def test_blocking_session_probes_run_outside_record_locks(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_owner = f"{_PARENT}#dead-ctrl"
    _edit(ledgers.child, owner_ref=session_owner, controllers=[_controller(session_owner)])
    locks_held = 0
    observed_while_probing: list[int] = []

    class TrackingLock(tracking._RecordLock):
        def __enter__(self) -> tracking._RecordLock:
            nonlocal locks_held
            held = super().__enter__()
            locks_held += 1
            return held

        def __exit__(self, *exc: Any) -> None:
            nonlocal locks_held
            locks_held -= 1
            super().__exit__(*exc)

    orig_verify = sessions.verify_worktree_active

    def wrapped_verify(*args: Any, **kwargs: Any) -> Any:
        observed_while_probing.append(locks_held)
        return orig_verify(*args, **kwargs)

    def wrapped_liveness(sid: str | None, **_kw: Any) -> str:
        observed_while_probing.append(locks_held)
        return "dead"

    orig_readiness = state_root.coordination_readiness

    def wrapped_readiness(*args: Any, **kwargs: Any) -> Any:
        observed_while_probing.append(locks_held)
        return orig_readiness(*args, **kwargs)

    orig_orphan_journal = receiving_allocation.orphan_retains_receiving_operation

    def wrapped_orphan_journal(*args: Any, **kwargs: Any) -> bool:
        observed_while_probing.append(locks_held)
        return orig_orphan_journal(*args, **kwargs)

    def wrapped_require_record(*args: Any, **kwargs: Any) -> None:
        observed_while_probing.append(locks_held)

    _edit(
        ledgers.recipient,
        owner_ref="remote-host/remote-proj/remote-parent",
        receiving_allocation={"version": 1, "phase": "linked"},
    )
    monkeypatch.setattr(tracking, "_RecordLock", TrackingLock)
    monkeypatch.setattr(sessions, "verify_worktree_active", wrapped_verify)
    monkeypatch.setattr(session_liveness, "session_liveness", wrapped_liveness)
    monkeypatch.setattr(state_root, "coordination_readiness", wrapped_readiness)
    monkeypatch.setattr(receiving_allocation, "orphan_retains_receiving_operation", wrapped_orphan_journal)
    monkeypatch.setattr(receiving_allocation, "require_record", wrapped_require_record)
    result = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert result["applied"]
    assert len(observed_while_probing) >= 5 and all(count == 0 for count in observed_while_probing)


@pytest.mark.parametrize("indirect", [False, True])
def test_refuses_recipient_owned_by_retained_child(
    ledgers: _Ledgers, tmp_path: Path, indirect: bool,
) -> None:
    if indirect:
        mid_checkout = tmp_path / _PROJECT / "checkouts" / "mid-child"
        _git("worktree", "add", "-b", "worktree/mid-child", str(mid_checkout), cwd=ledgers.anchor)
        mid_path = ledgers.child.parent / "mid-child.yaml"
        mid_ref = f"{_HOST}/{_PROJECT}/mid-child"
        _write(mid_path, {
            "worktree_id": "mid-child", "branch": "worktree/mid-child",
            "worktree_path": str(mid_checkout), "repo": _PROJECT,
            "machine": _HOST, "platform": cfg.detect_platform(),
            "machine_identity_version": 1, "environment": cfg.detect_platform(),
            "execution_machine": _HOST, "creation_nonce": "example-mid-child",
            "created_at": _STAMP, "status": "active", "owner_ref": _CHILD,
            "sessions": [], "resources": [{
                "kind": "worktree", "ref": ledgers.recipient_ref, "state": "active",
                "created_at": _STAMP, "note": "descendant",
            }],
        })
        _edit(ledgers.child, resources=[{
            "kind": "worktree", "ref": mid_ref, "state": "active",
            "created_at": _STAMP, "note": "direct child",
        }])
        _edit(ledgers.recipient, owner_ref=mid_ref)
    else:
        _edit(ledgers.child, resources=[{
            "kind": "worktree", "ref": ledgers.recipient_ref, "state": "active",
            "created_at": _STAMP, "note": "direct child",
        }])
        _edit(ledgers.recipient, owner_ref=_CHILD)
    _assert_refused(ledgers, "cannot be owned by the retained child")


def test_interrupted_transfer_refuses_second_recipient_until_first_resumes(
    ledgers: _Ledgers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    alt_checkout = tmp_path / _PROJECT / "checkouts" / "alt-owner"
    _git("worktree", "add", "-b", "worktree/alt-owner", str(alt_checkout), cwd=ledgers.anchor)
    alt_path = ledgers.child.parent / "alt-owner.yaml"
    alt_ref = f"{_HOST}/{_PROJECT}/alt-owner"
    _write(alt_path, {
        "worktree_id": "alt-owner", "branch": "worktree/alt-owner",
        "worktree_path": str(alt_checkout), "repo": _PROJECT,
        "machine": _HOST, "platform": cfg.detect_platform(),
        "machine_identity_version": 1, "environment": cfg.detect_platform(),
        "execution_machine": _HOST, "creation_nonce": "example-alt-owner",
        "created_at": _STAMP, "status": "active", "sessions": [], "resources": [],
    })
    # Simulate a hard process crash after saving recipient A and its pending intent,
    # before saving child (bypassing the in-process rollback handler).
    original_save = tracking.save_record

    class _SimulatedCrash(BaseException):
        pass

    def crash_on_child(record: tracking.WorktreeRecord, path: Path | None = None, **kwargs: Any) -> None:
        if path is not None and path.resolve() == ledgers.child.resolve():
            raise _SimulatedCrash("hard process exit")
        original_save(record, path, **kwargs)

    monkeypatch.setattr(tracking, "save_record", crash_on_child)
    with pytest.raises(_SimulatedCrash):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    monkeypatch.setattr(tracking, "save_record", original_save)

    intent = ledgers.child.with_name("retained-child.custody-recovery.json")
    assert intent.is_file()
    alt_before = alt_path.read_bytes()
    for op in (recovery.preview, recovery.apply):
        with pytest.raises(recovery.CustodyRecoveryError, match="interrupted custody recovery"):
            op(_CHILD, recipient_ref=alt_ref)
    assert alt_path.read_bytes() == alt_before
    assert tracking.load_record(alt_path).resources == []

    # Resuming the original recipient completes the transfer and clears the intent file.
    resumed = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert resumed["applied"] and not intent.exists()
    assert len(tracking.load_record(ledgers.recipient).resources) == 1
    assert tracking.load_record(ledgers.child).owner_ref == ledgers.recipient_ref
    assert tracking.load_record(alt_path).resources == []


def test_admits_receipt_backed_recipient_with_remote_creator(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _edit(
        ledgers.recipient,
        owner_ref="remote-host/remote-proj/remote-parent",
        receiving_allocation={"version": 1, "phase": "linked"},
    )
    monkeypatch.setattr(receiving_allocation, "require_record", lambda *_a, **_kw: None)
    preview = recovery.preview(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert preview["eligible"]
    result = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert result["applied"] and tracking.load_record(ledgers.child).owner_ref == ledgers.recipient_ref


def test_completed_intent_left_after_child_save_crash_allows_subsequent_recovery(
    ledgers: _Ledgers, tmp_path: Path,
) -> None:
    first = recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert first["applied"]
    # Simulate a crash right after saving the child, leaving the completed intent file on disk.
    intent = ledgers.child.with_name("retained-child.custody-recovery.json")
    intent.write_text(json.dumps({
        "version": 1,
        "child_ref": _CHILD,
        "child_creation_nonce": "example-retained-child",
        "original_parent_ref": _PARENT,
        "recipient_ref": ledgers.recipient_ref,
    }), encoding="utf-8")

    # Later, the new owner releases the child and finalizes; a third owner recovers custody.
    _edit(
        ledgers.recipient,
        status="finalized",
        resources=[_edge(state="released")],
    )
    next_checkout = tmp_path / _PROJECT / "checkouts" / "third-owner"
    _git("worktree", "add", "-b", "worktree/third-owner", str(next_checkout), cwd=ledgers.anchor)
    next_path = ledgers.child.parent / "third-owner.yaml"
    next_ref = f"{_HOST}/{_PROJECT}/third-owner"
    _write(next_path, {
        "worktree_id": "third-owner", "branch": "worktree/third-owner",
        "worktree_path": str(next_checkout), "repo": _PROJECT,
        "machine": _HOST, "platform": cfg.detect_platform(),
        "machine_identity_version": 1, "environment": cfg.detect_platform(),
        "execution_machine": _HOST, "creation_nonce": "example-third-owner",
        "created_at": _STAMP, "status": "active", "sessions": [], "resources": [],
    })
    intent_before = intent.read_bytes()
    preview = recovery.preview(_CHILD, recipient_ref=next_ref)
    assert preview["eligible"] and preview["original_parent"]["ref"] == ledgers.recipient_ref
    assert intent.read_bytes() == intent_before  # preview never mutates disk
    second = recovery.apply(_CHILD, recipient_ref=next_ref)
    assert second["applied"] and not intent.exists()
    assert tracking.load_record(ledgers.child).owner_ref == next_ref
    assert len(tracking.load_record(next_path).resources) == 1


def test_refuses_when_creation_journal_changes_during_inactivity_probe(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = ledgers.snapshots()
    journal = ledgers.child.parent.parent / "workspace-creation.sqlite3"
    orig_verify = recovery._verify_inactivity

    def mutate_journal_during_probe(proof: Any) -> None:
        orig_verify(proof)
        conn = creation_requests._connection(journal)
        conn.close()

    monkeypatch.setattr(recovery, "_verify_inactivity", mutate_journal_during_probe)
    with pytest.raises(recovery.CustodyRecoveryError, match="tracking record changed; inspect again"):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert ledgers.snapshots() == before


@pytest.mark.parametrize("ledgers", [("recipient-proj", "")], indirect=True)
def test_refuses_when_existing_wal_changes_between_qualification_and_commit(
    ledgers: _Ledgers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _edit(
        ledgers.recipient,
        owner_ref="remote-host/remote-proj/remote-parent",
        receiving_allocation={"version": 1, "phase": "linked"},
    )
    monkeypatch.setattr(receiving_allocation, "require_record", lambda *_a, **_kw: None)
    journal = ledgers.recipient.parent.parent / "workspace-creation.sqlite3"
    wal = journal.parent / f"{journal.name}-wal"
    journal.write_bytes(b"main-db")
    wal.write_bytes(b"wal-v1")
    before = ledgers.snapshots()
    orig_verify = recovery._verify_inactivity

    def mutate_existing_wal(proof: Any) -> None:
        orig_verify(proof)
        wal.write_bytes(b"wal-v2-committed-update")

    monkeypatch.setattr(recovery, "_verify_inactivity", mutate_existing_wal)
    with pytest.raises(recovery.CustodyRecoveryError, match="tracking record changed; inspect again"):
        recovery.apply(_CHILD, recipient_ref=ledgers.recipient_ref)
    assert ledgers.snapshots() == before





