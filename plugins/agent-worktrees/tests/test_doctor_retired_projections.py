"""Tests for the sunsettable retired instruction-projection ``doctor`` check."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
from typing import Callable, cast

import pytest
import yaml

from agent_worktrees import (
    __main__ as main,
    config as cfg,
    doctor_render,
    retired_projection_doctor as rpd,
    static_instructions as si,
    tracking,
)

_GIT = [
    "git",
    "-c", "user.name=Fixture",
    "-c", "user.email=fixture@example.invalid",
    "-c", "commit.gpgsign=false",
]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [*_GIT, "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _repo(path: Path, *, commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    if commit:
        (path / "README.md").write_text("fixture\n", encoding="utf-8")
        _git(path, "add", "README.md")
        _git(path, "commit", "-q", "-m", "fixture")
    return path


def _write(path: Path, content: str = "copy\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _exclude(root: Path) -> Path:
    return root / ".git" / "info" / "exclude"


def _link_directory(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        pytest.skip("directory links are unavailable")
    import _winapi

    create_junction = cast(Callable[[str, str], None], getattr(_winapi, "CreateJunction"))
    try:
        create_junction(str(target), str(link))
    except OSError:
        pytest.skip("directory junctions are unavailable")


def _write_repos_yaml(home: Path, entries: dict[str, dict[str, object]]) -> None:
    reg_dir = home / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / "repos.yaml").write_text(
        yaml.safe_dump({"repos": entries}), encoding="utf-8",
    )


def test_readonly_reports_all_retired_classes_without_modifying_files(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    gen = _write(root / si.NAMESPACE / "market" / "plug" / "rule.local.instructions.md")
    ctx = _write(root / si.CONTEXT_LOCALS_NAMESPACE / "plug" / "guide.md")
    loc = _write(root / si.INSTRUCTIONS_NAMESPACE / "legacy.local.instructions.md")
    nested_loc = _write(
        root / si.INSTRUCTIONS_NAMESPACE / "sub" / "nested.LOCAL.INSTRUCTIONS.MD",
    )
    hand_authored = _write(root / si.INSTRUCTIONS_NAMESPACE / "team.instructions.md")
    meta_retired = _write(root / ".git" / "agent-worktrees-local-guidance" / "owners.json", "{}\n")
    meta_live = _write(root / ".git" / "agent-worktrees-local-guidance" / "request.json", "{}\n")
    exclude_bytes = f"*.log\n{si.EXCLUDE_RULE}\nbuild/\n".encode("utf-8")
    _exclude(root).write_bytes(exclude_bytes)

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    report = rpd.audit_targets([target], apply=False)

    assert report["mode"] == "report"
    assert report["checked"] == 1
    assert report["affected"] == 1
    assert report["files_found"] == 5
    assert report["files_removed"] == 0
    assert report["exclude_rules_found"] == 1
    assert report["exclude_rules_removed"] == 0
    assert report["failure_count"] == 0

    items = cast(list[dict[str, object]], report["items"])
    assert len(items) == 1
    item = items[0]
    assert item["generated_files"] == {"found": 1, "removed": 0}
    assert item["context_locals_files"] == {"found": 1, "removed": 0}
    assert item["local_instruction_files"] == {"found": 2, "removed": 0}
    assert item["metadata_files"] == {"found": 1, "removed": 0}
    assert item["exclude_rule"] == {"found": True, "removed": False}

    # Read-only mode must leave every single artifact intact.
    for path in (gen, ctx, loc, nested_loc, hand_authored, meta_retired, meta_live):
        assert path.is_file()
    assert _exclude(root).read_bytes() == exclude_bytes


def test_fix_cleans_anchor_and_linked_worktree_and_shared_exclude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    anchor = _repo(tmp_path / "anchor")
    worktree = tmp_path / "anchor.worktrees" / "wt-1"
    worktree.parent.mkdir(parents=True)
    _git(anchor, "worktree", "add", "-q", "--detach", str(worktree))

    # Populate anchor and linked worktree + a reference repo that must be ignored.
    _write(anchor / si.NAMESPACE / "a.md")
    _write(anchor / si.CONTEXT_LOCALS_NAMESPACE / "a.md")
    _write(worktree / si.NAMESPACE / "b.md")
    _write(worktree / si.INSTRUCTIONS_NAMESPACE / "nested" / "old.local.instructions.md")
    keep_anchor = _write(anchor / si.INSTRUCTIONS_NAMESPACE / "team.instructions.md")
    keep_wt = _write(worktree / si.INSTRUCTIONS_NAMESPACE / "team.instructions.md")
    _write(anchor / ".git" / "agent-worktrees-local-guidance" / "publication.json", "{}\n")
    keep_meta = _write(anchor / ".git" / "agent-worktrees-local-guidance" / "request.json", "{}\n")
    _exclude(anchor).write_bytes(f"*.log\n{si.EXCLUDE_RULE}\n".encode("utf-8"))

    ref_repo = _repo(tmp_path / "ref-repo")
    ref_copy = _write(ref_repo / si.NAMESPACE / "untouched.md")

    _write_repos_yaml(tmp_path, {
        "demo": {"class": "worktree", plat: str(anchor)},
        "ref": {"class": "reference", plat: str(ref_repo)},
    })

    # Read-only discovery finds anchor + linked worktree, never the reference repo.
    before = rpd.doctor_report(apply=False)
    assert before["checked"] == 2
    assert before["affected"] == 2
    assert before["files_found"] == 5
    assert before["exclude_rules_found"] == 1
    assert before["files_removed"] == 0

    # --fix removes everything across anchor and worktree, then removes shared exclude once.
    fixed = rpd.doctor_report(apply=True)
    assert fixed["mode"] == "fix"
    assert fixed["checked"] == 2
    assert fixed["files_found"] == 5
    assert fixed["files_removed"] == 5
    assert fixed["exclude_rules_found"] == 1
    assert fixed["exclude_rules_removed"] == 1
    assert fixed["failure_count"] == 0

    assert not (anchor / si.NAMESPACE).exists()
    assert not (anchor / si.CONTEXT_LOCALS_NAMESPACE).exists()
    assert not (worktree / si.NAMESPACE).exists()
    assert not (worktree / si.INSTRUCTIONS_NAMESPACE / "nested").exists()
    assert (worktree / si.INSTRUCTIONS_NAMESPACE).is_dir()
    assert keep_anchor.is_file() and keep_wt.is_file() and keep_meta.is_file()
    assert _exclude(anchor).read_bytes() == b"*.log\n"
    # Reference repo was skipped completely.
    assert ref_copy.is_file()

    # Subsequent read-only run is completely clean.
    after = rpd.doctor_report(apply=False)
    assert after["affected"] == 0
    assert after["files_found"] == 0
    assert after["dirs_found"] == 0
    assert after["exclude_rules_found"] == 0


def test_preserves_tracked_staged_deleted_and_non_projection_files(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    tracked_gen = _write(root / si.NAMESPACE / "tracked.md")
    tracked_ctx = _write(root / si.CONTEXT_LOCALS_NAMESPACE / "tracked.md")
    tracked_loc = _write(root / si.INSTRUCTIONS_NAMESPACE / "tracked.local.instructions.md")
    staged_del = _write(root / si.INSTRUCTIONS_NAMESPACE / "staged.local.instructions.md")
    _git(root, "add", "-f", "--", str(tracked_gen), str(tracked_ctx), str(tracked_loc), str(staged_del))
    _git(root, "commit", "-q", "-m", "tracked fixtures")
    _git(root, "rm", "-q", "--cached", "--", str(staged_del))

    untracked_loc = _write(root / si.INSTRUCTIONS_NAMESPACE / "stale.local.instructions.md")
    normal_inst = _write(root / si.INSTRUCTIONS_NAMESPACE / "normal.instructions.md")
    _exclude(root).write_bytes(f"{si.EXCLUDE_RULE}\n".encode("utf-8"))

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    report = rpd.audit_targets([target], apply=False)
    assert report["files_found"] == 1
    # Exclude rule is NOT flagged as removable because tracked_gen keeps NAMESPACE alive.
    assert report["exclude_rules_found"] == 0

    fixed = rpd.audit_targets([target], apply=True)
    assert fixed["files_removed"] == 1
    assert fixed["exclude_rules_removed"] == 0
    assert not untracked_loc.exists()
    for preserved in (tracked_gen, tracked_ctx, tracked_loc, staged_del, normal_inst):
        assert preserved.is_file()
    assert _exclude(root).read_bytes() == f"{si.EXCLUDE_RULE}\n".encode("utf-8")


def test_skips_links_submodules_and_nested_repositories(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    keep_outside = _write(outside / "keep.md")
    root = _repo(tmp_path / "repo")

    # Symlinked/junctioned context-locals directory.
    ctx_dir = root / si.CONTEXT_LOCALS_NAMESPACE
    ctx_dir.parent.mkdir(parents=True)
    _link_directory(ctx_dir, outside)

    # Nested directory link + nested Git repo inside generated namespace.
    ns_dir = root / si.NAMESPACE
    ns_dir.mkdir(parents=True)
    _link_directory(ns_dir / "linked-sub", outside)
    nested_repo = ns_dir / "nested-repo"
    _write(nested_repo / ".git", "gitdir: elsewhere\n")
    nested_file = _write(nested_repo / "secret.md")
    untracked_gen = _write(ns_dir / "copy.md")

    # Nested Git repo inside .github/instructions containing a *.local.instructions.md file.
    inst_nested = root / si.INSTRUCTIONS_NAMESPACE / "subrepo"
    _write(inst_nested / ".git", "gitdir: elsewhere\n")
    inst_nested_file = _write(inst_nested / "inside.local.instructions.md")

    # Uninitialized gitlink inside generated namespace.
    head = _git(root, "rev-parse", "HEAD").strip()
    gitlink_rel = f"{si.NAMESPACE}/vendor"
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{head},{gitlink_rel}")
    gitlink_file = _write(root / gitlink_rel / "mod.md")

    _exclude(root).write_bytes(f"{si.EXCLUDE_RULE}\n".encode("utf-8"))

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    report = rpd.audit_targets([target], apply=False)
    assert report["files_found"] == 1
    assert cast(int, report["failure_count"]) >= 1
    assert cast(int, report["skipped_count"]) >= 2

    fixed = rpd.audit_targets([target], apply=True)
    assert fixed["files_removed"] == 1
    assert fixed["exclude_rules_removed"] == 0
    assert not untracked_gen.exists()
    assert keep_outside.is_file()
    assert nested_file.is_file()
    assert inst_nested_file.is_file()
    assert gitlink_file.is_file()
    assert os.path.lexists(ctx_dir)
    assert os.path.lexists(ns_dir / "linked-sub")
    assert _exclude(root).read_bytes() == f"{si.EXCLUDE_RULE}\n".encode("utf-8")


def test_empty_retired_directories_reported_and_pruned(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    (root / si.NAMESPACE / "sub").mkdir(parents=True)
    (root / si.CONTEXT_LOCALS_NAMESPACE).mkdir(parents=True)
    _exclude(root).write_bytes(f"{si.EXCLUDE_RULE}\n".encode("utf-8"))

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    before = rpd.audit_targets([target], apply=False)
    assert before["files_found"] == 0
    assert before["dirs_found"] == 2
    assert before["exclude_rules_found"] == 1

    fixed = rpd.audit_targets([target], apply=True)
    assert fixed["dirs_removed"] == 3  # NAMESPACE/sub, NAMESPACE, CONTEXT_LOCALS_NAMESPACE
    assert fixed["exclude_rules_removed"] == 1
    assert not (root / si.NAMESPACE).exists()
    assert not (root / si.CONTEXT_LOCALS_NAMESPACE).exists()
    assert (root / ".github" / "copilot").is_dir()
    assert (root / ".github" / "instructions").is_dir()
    assert _exclude(root).read_bytes() == b""


def test_shared_exclude_retained_when_unscanned_worktree_still_has_namespace(tmp_path: Path) -> None:
    anchor = _repo(tmp_path / "anchor")
    unscanned = tmp_path / "unscanned-wt"
    _git(anchor, "worktree", "add", "-q", "--detach", str(unscanned))
    _write(anchor / si.NAMESPACE / "a.md")
    _write(unscanned / si.NAMESPACE / "b.md")
    _exclude(anchor).write_bytes(f"{si.EXCLUDE_RULE}\n".encode("utf-8"))

    only_anchor = [rpd.CheckoutTarget(repo="demo", kind="anchor", path=anchor)]
    before = rpd.audit_targets(only_anchor, apply=False)
    assert before["files_found"] == 1
    assert before["exclude_rules_found"] == 0

    fixed = rpd.audit_targets(only_anchor, apply=True)
    assert fixed["files_removed"] == 1
    assert fixed["exclude_rules_removed"] == 0
    assert _exclude(anchor).read_bytes() == f"{si.EXCLUDE_RULE}\n".encode("utf-8")


def test_refuses_directory_redirected_during_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    ctx_dir = root / si.CONTEXT_LOCALS_NAMESPACE
    _write(ctx_dir / "copy.md")
    outside = tmp_path / "outside"
    original = si._tracked_under

    def tracked_under(root_path: Path, namespace: str, *, deadline: float | None) -> set[str]:
        result = original(root_path, namespace, deadline=deadline)
        if namespace == si.CONTEXT_LOCALS_NAMESPACE and not outside.exists():
            ctx_dir.rename(outside)
            _link_directory(ctx_dir, outside)
        return result

    monkeypatch.setattr(si, "_tracked_under", tracked_under)

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    fixed = rpd.audit_targets([target], apply=True)

    assert fixed["files_removed"] == 0
    assert (outside / "copy.md").is_file()
    items = cast(list[dict[str, object]], fixed["items"])
    assert any("no longer a plain directory" in msg for msg in cast(list[str], items[0]["skipped"]))


def test_cmd_doctor_json_and_render_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    cfg.set_active_project("demo")
    try:
        projects_path = cfg.install_dir() / "projects.yaml"
        projects_path.parent.mkdir(parents=True, exist_ok=True)
        projects_path.write_text(yaml.safe_dump({"projects": {"demo": {}}}), encoding="utf-8")

        wt = _repo(tmp_path / "demo.worktrees" / "wt-demo")
        stale = _write(wt / si.INSTRUCTIONS_NAMESPACE / "old.local.instructions.md")
        tracking_dir = cfg.project_dir("demo") / "worktrees"
        tracking.create_new_record(
            worktree_id="wt-demo",
            branch="worktree/wt-demo",
            worktree_path=str(wt),
            repo="demo",
            machine="host",
            platform_name=cfg.detect_platform(),
            tracking_path=tracking_dir,
        )

        # Read-only doctor --json reports finding without removing file.
        args = argparse.Namespace(fix=False, json=True)
        assert main.cmd_doctor(args) == 0
        payload = json.loads(capfd.readouterr().out)
        section = payload["retired_instruction_projections"]
        assert section["mode"] == "report"
        assert section["files_found"] == 1
        assert section["files_removed"] == 0
        assert stale.is_file()

        # doctor --fix --json removes the retired file.
        args_fix = argparse.Namespace(fix=True, json=True)
        assert main.cmd_doctor(args_fix) == 0
        payload_fix = json.loads(capfd.readouterr().out)
        section_fix = payload_fix["retired_instruction_projections"]
        assert section_fix["mode"] == "fix"
        assert section_fix["files_found"] == 1
        assert section_fix["files_removed"] == 1
        assert not stale.exists()
    finally:
        cfg.set_active_project(None)

    # Render helper handles report, fix, clean, and None cleanly.
    doctor_render.render_retired_projection_report(None, applied=False)
    assert capfd.readouterr().out == ""

    doctor_render.render_retired_projection_report(section, applied=False)
    out_report = capfd.readouterr().out
    assert "Retired instruction projections: 1 file(s)" in out_report
    assert "doctor --fix" in out_report

    doctor_render.render_retired_projection_report(section_fix, applied=True)
    out_fix = capfd.readouterr().out
    assert "removed 1/1 file(s)" in out_fix


def test_historical_tracking_record_does_not_readd_reference_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    ref_anchor = _repo(tmp_path / "ref-anchor")
    ref_wt = tmp_path / "ref-anchor.worktrees" / "wt-old"
    ref_wt.parent.mkdir(parents=True)
    _git(ref_anchor, "worktree", "add", "-q", "--detach", str(ref_wt))
    anchor_file = _write(ref_anchor / si.NAMESPACE / "keep-anchor.md")
    wt_file = _write(ref_wt / si.INSTRUCTIONS_NAMESPACE / "keep.local.instructions.md")

    _write_repos_yaml(tmp_path, {
        "refproj": {"class": "reference", plat: str(ref_anchor)},
    })
    # Historical tracking records remain under both the repo's own project dir
    # and a different project name pointing at the same reference clone.
    tracking.create_new_record(
        worktree_id="wt-old",
        branch="worktree/wt-old",
        worktree_path=str(ref_wt),
        repo="refproj",
        machine="host",
        platform_name=plat,
        tracking_path=cfg.project_dir("refproj") / "worktrees",
    )
    tracking.create_new_record(
        worktree_id="wt-alias",
        branch="worktree/wt-alias",
        worktree_path=str(ref_wt),
        repo="otherproj",
        machine="host",
        platform_name=plat,
        tracking_path=cfg.project_dir("otherproj") / "worktrees",
    )

    fixed = rpd.doctor_report(["refproj", "otherproj"], active_project="refproj", apply=True)
    assert fixed["checked"] == 0
    assert fixed["files_found"] == 0
    assert fixed["files_removed"] == 0
    assert anchor_file.is_file()
    assert wt_file.is_file()


def test_corrupt_git_pointer_reports_failure_without_aborting_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    broken = tmp_path / "broken-repo"
    broken.mkdir()
    # Invalid UTF-8 bytes in .git pointer file.
    (broken / ".git").write_bytes(b"\xff\xfeinvalid-utf8\n")

    healthy = _repo(tmp_path / "healthy-repo")
    stale = _write(healthy / si.NAMESPACE / "stale.md")

    _write_repos_yaml(tmp_path, {
        "aaa-broken": {"class": "worktree", plat: str(broken)},
        "zzz-healthy": {"class": "worktree", plat: str(healthy)},
    })

    report = rpd.doctor_report(apply=False)
    assert report["checked"] == 2
    assert report["affected"] == 2
    assert report["files_found"] == 1
    assert report["failure_count"] == 1
    items = cast(list[dict[str, object]], report["items"])
    broken_item = next(i for i in items if i["repo"] == "aaa-broken")
    assert any("cannot resolve Git directories" in msg for msg in cast(list[str], broken_item["failures"]))
    assert stale.is_file()

    fixed = rpd.doctor_report(apply=True)
    assert fixed["checked"] == 2
    assert fixed["files_removed"] == 1
    assert fixed["failure_count"] == 1
    assert not stale.exists()


def test_refuses_metadata_unlink_when_parent_directory_redirected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _repo(tmp_path / "repo")
    meta_dir = root / ".git" / "agent-worktrees-local-guidance"
    _write(meta_dir / "owners.json", "{}\n")
    outside = tmp_path / "outside-meta"
    keep = _write(outside / "owners.json", "keep\n")
    original = si._list_retired_metadata

    def redirected_list(git_dir: Path) -> list[Path]:
        paths = original(git_dir)
        if paths and meta_dir.is_dir() and not meta_dir.is_symlink():
            backup = tmp_path / "moved-meta"
            meta_dir.rename(backup)
            _link_directory(meta_dir, outside)
        return paths

    monkeypatch.setattr(si, "_list_retired_metadata", redirected_list)

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    fixed = rpd.audit_targets([target], apply=True)

    assert fixed["files_removed"] == 0
    assert keep.read_text(encoding="utf-8") == "keep\n"
    items = cast(list[dict[str, object]], fixed["items"])
    assert any(
        "no longer a plain directory" in msg
        for msg in cast(list[str], items[0]["skipped"])
    )


def test_preserves_files_below_uninitialized_ancestor_submodule_gitlink(tmp_path: Path) -> None:
    root = _repo(tmp_path / "repo")
    head = _git(root, "rev-parse", "HEAD").strip()
    # Register an uninitialized submodule gitlink on an ancestor of context-locals.
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{head},.github/copilot")
    sub_file = _write(root / si.CONTEXT_LOCALS_NAMESPACE / "from-submodule.md")

    target = rpd.CheckoutTarget(repo="demo", kind="anchor", path=root)
    before = rpd.audit_targets([target], apply=False)
    assert before["files_found"] == 0
    assert before["dirs_found"] == 0

    fixed = rpd.audit_targets([target], apply=True)
    assert fixed["files_removed"] == 0
    assert fixed["dirs_removed"] == 0
    assert sub_file.is_file()


def test_audits_and_cleans_obsolete_exclude_in_bare_anchor_without_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    bare = tmp_path / "bare.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q")
    exclude = bare / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_bytes(f"*.log\n{si.EXCLUDE_RULE}\n".encode("utf-8"))

    _write_repos_yaml(tmp_path, {
        "bare-demo": {"class": "worktree", plat: str(bare)},
    })

    before = rpd.doctor_report(apply=False)
    assert before["checked"] == 1
    assert before["affected"] == 1
    assert before["exclude_rules_found"] == 1
    assert before["exclude_rules_removed"] == 0
    assert si.EXCLUDE_RULE.encode("utf-8") in exclude.read_bytes()

    fixed = rpd.doctor_report(apply=True)
    assert fixed["checked"] == 1
    assert fixed["exclude_rules_found"] == 1
    assert fixed["exclude_rules_removed"] == 1
    assert exclude.read_bytes() == b"*.log\n"

    after = rpd.doctor_report(apply=False)
    assert after["affected"] == 0
    assert after["exclude_rules_found"] == 0


def test_worktree_discovery_failure_reported_instead_of_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    anchor = _repo(tmp_path / "anchor")
    _write_repos_yaml(tmp_path, {
        "demo": {"class": "worktree", plat: str(anchor)},
    })
    monkeypatch.setattr(
        rpd,
        "_clone_worktree_paths",
        lambda *_a, **_k: (None, "TimeoutExpired: git worktree list timed out"),
    )

    report = rpd.doctor_report(apply=False)
    assert report["checked"] == 1
    assert report["affected"] == 1
    assert report["failure_count"] == 1
    items = cast(list[dict[str, object]], report["items"])
    assert any(
        "cannot list linked worktrees" in msg
        for msg in cast(list[str], items[0]["failures"])
    )

    doctor_render.render_retired_projection_report(report, applied=False)
    rendered = capfd.readouterr().out
    assert "1 failed" in rendered
    assert "cannot list linked worktrees" in rendered
    assert "clean (" not in rendered


def test_malformed_repos_yaml_fails_closed_without_deleting_tracked_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "_home", lambda: tmp_path)
    monkeypatch.setenv("AGENT_HOME", str(tmp_path))
    plat = cfg.detect_platform()

    wt = _repo(tmp_path / "refproj.worktrees" / "wt-1")
    keep = _write(wt / si.NAMESPACE / "keep.md")
    tracking.create_new_record(
        worktree_id="wt-1",
        branch="worktree/wt-1",
        worktree_path=str(wt),
        repo="refproj",
        machine="host",
        platform_name=plat,
        tracking_path=cfg.project_dir("refproj") / "worktrees",
    )

    reg_dir = tmp_path / ".agent-worktrees"
    reg_dir.mkdir(parents=True, exist_ok=True)
    # Present but malformed YAML document (not a mapping).
    (reg_dir / "repos.yaml").write_text("- invalid-list\n", encoding="utf-8")

    report = rpd.doctor_report(["refproj"], active_project="refproj", apply=False)
    assert report["checked"] == 0
    assert report["affected"] == 1
    assert report["failure_count"] == 1
    assert report["files_found"] == 0
    items = cast(list[dict[str, object]], report["items"])
    assert any("cannot read repos.yaml" in msg for msg in cast(list[str], items[0]["failures"]))

    fixed = rpd.doctor_report(["refproj"], active_project="refproj", apply=True)
    assert fixed["failure_count"] == 1
    assert fixed["files_removed"] == 0
    assert keep.is_file()

    doctor_render.render_retired_projection_report(fixed, applied=True)
    rendered = capfd.readouterr().out
    assert "1 failed" in rendered
    assert "cannot read repos.yaml" in rendered
    assert "clean (" not in rendered
