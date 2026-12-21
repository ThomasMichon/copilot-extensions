"""Resolve harness and incoming release before handing off to the staged Manager."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

KIT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(KIT / "worktree-manager" / "src"), str(KIT / "tools"),
                str(KIT / "libs" / "agent-procutil" / "src")]

from worktree_manager import bootstrap_harness as harness
from worktree_manager import bootstrap_pairing
from worktree_manager import (
    promoted_footprint, registered_suite, runtime_source_repository, source_config,
    toolchain_config,
)
from worktree_manager.onboarding_failure import phase


def require_onboarding(python: Path, env: dict[str, str], *, local_promoted: bool = False) -> None:
    probe = subprocess.run(
        [str(python), "-I", "-B", "-c",
         "import importlib.util,sys; sys.exit(importlib.util.find_spec("
         "'worktree_manager.harness_onboarding') is None)"],
        env=env, timeout=30, check=False,
    )
    if probe.returncode:
        raise RuntimeError("Selected Manager does not provide harness onboarding; no app slots staged")
    if local_promoted:
        help_probe = subprocess.run(
            [str(python), "-I", "-B", "-m", "worktree_manager.harness_onboarding", "--help"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        if help_probe.returncode or "--local-promoted-footprint" not in help_probe.stdout:
            raise RuntimeError(
                "Selected Manager does not support --local-promoted-footprint onboarding; no app slots staged"
            )


def selected_companions(root: Path, default: str, anchors: dict[str, Path], explicit: str | None,
                        drive: Path | None) -> dict[str, str]:
    selections = {}
    for project, selected in anchors.items():
        remote = (harness._git(selected, "remote", "get-url", "origin")
                  if "origin" in harness._git(selected, "remote").splitlines() else "")
        kind, value = bootstrap_pairing.select(
            root / "repos" / project / "config.yaml", remote, explicit if project == default else None, drive,
        )
        if kind in {"explicit", "portable"} and value:
            selections[project] = value
    return selections


def resolve_commit(checkout: Path, reference: str) -> str:
    if reference == "main" or reference.startswith("refs/heads/"):
        reference = "refs/remotes/origin/" + reference.removeprefix("refs/heads/")
    elif not reference.startswith("refs/"):
        remote = "refs/remotes/origin/" + reference
        # A fresh clone creates a local branch only for the default branch.
        if remote in harness._git(checkout, "for-each-ref", "--format=%(refname)", remote).splitlines():
            tag = "refs/tags/" + reference
            if tag in harness._git(checkout, "for-each-ref", "--format=%(refname)", tag).splitlines():
                raise ValueError("Ambiguous suite reference; qualify the branch or tag")
            reference = remote
    return harness._git(checkout, "rev-parse", "--verify", "--end-of-options", reference + "^{commit}")


def apply_bootstrap_toolchain(
    *, root: Path, workspace: Path, feed_proxy: str | None,
    toolchain_path: str | None, anchor: Path | None = None,
) -> bool:
    """Persist feed proxy or toolchain.conf defaults to uv.toml and pip config."""
    selected = Path(toolchain_path) if toolchain_path else None
    if selected is None and anchor is not None:
        candidate = anchor / ".copilot-extensions" / "toolchain.conf"
        if candidate.is_file() or candidate.is_symlink():
            selected = candidate
    if feed_proxy and selected is not None:
        values = toolchain_config.read_configuration(selected)
        existing_index = values.get("python_index_url")
        if existing_index and existing_index.rstrip("/") != feed_proxy.rstrip("/"):
            raise ValueError("Explicit --feed-proxy conflicts with python_index_url in toolchain configuration")
        values["python_index_url"] = feed_proxy
        merged = workspace / "merged-toolchain.conf"
        merged.write_text(
            "schema=1\n" + "".join(f"{key}={val}\n" for key, val in values.items()),
            encoding="ascii",
        )
        toolchain_config.apply_configuration(merged, root=root)
        return True
    if feed_proxy:
        generated = workspace / "feed-proxy-toolchain.conf"
        generated.write_text(f"schema=1\npython_index_url={feed_proxy}\n", encoding="ascii")
        toolchain_config.apply_configuration(generated, root=root)
        return True
    if selected is not None:
        toolchain_config.apply_configuration(selected, root=root)
        return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--srcroot", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--repo")
    parser.add_argument("--knowledge-repo")
    parser.add_argument("--promoted-footprint")
    parser.add_argument("--feed-proxy")
    parser.add_argument("--toolchain-config")
    parser.add_argument("--stage", action="store_true")
    args = parser.parse_args()
    root = args.root.absolute()
    apply_bootstrap_toolchain(
        root=root, workspace=args.workspace,
        feed_proxy=args.feed_proxy, toolchain_path=args.toolchain_config,
    )
    anchor = None
    if args.repo:
        harness.first_registration(root, args.srcroot.absolute(), args.repo)
    if (root / "registry").exists():
        anchor = harness.refresh_registrations(root, args.srcroot.absolute(), args.repo)
    if anchor is not None and not args.toolchain_config:
        anchor_tc = anchor / ".copilot-extensions" / "toolchain.conf"
        if anchor_tc.is_file() or anchor_tc.is_symlink():
            apply_bootstrap_toolchain(
                root=root, workspace=args.workspace,
                feed_proxy=args.feed_proxy, toolchain_path=None, anchor=anchor,
            )
    selections: dict[str, str] = {}
    if anchor is not None:
        default, anchors = registered_suite.registrations(root)
        drive = os.environ.get("OneDrive")
        selections = selected_companions(root, default, anchors, args.knowledge_repo, Path(drive) if drive else None)
    deadline = time.monotonic() + 1800
    override = promoted_footprint.resolve_promoted_footprint_override(
        explicit=args.promoted_footprint, root=root, deadline=deadline,
    )
    local_promoted_folder: Path | None = None
    checkout: Path | None = None
    url = ""
    if override is not None:
        folder, metadata = override
        if metadata["kind"] == "local-promotion":
            local_promoted_folder = promoted_footprint.promoted_generation_root(folder, metadata)
            commit = metadata["manifest"]["source_commit"]
            print(f"Selected local promoted footprint {folder} at {commit}", flush=True)
        else:
            origin = harness._git(folder, "remote", "get-url", "origin")
            _, url = harness._github(origin)
            checkout = args.workspace / "source"
            harness._git(
                args.workspace, "clone", "--no-checkout", "--no-recurse-submodules", "--", str(folder), str(checkout),
            )
            validated_commit = metadata["commit"]
            harness._git(checkout, "fetch", "--no-tags", "--", str(folder), validated_commit)
            commit = harness._git(
                checkout, "rev-parse", "--verify", "--end-of-options", validated_commit + "^{commit}",
            )
            harness._git(checkout, "remote", "set-url", "origin", url)
            promoted_footprint.validate_promoted_commit(checkout, commit, deadline=deadline)
            print(f"Selected {url} {validated_commit} from {folder}", flush=True)
    else:
        selection = runtime_source_repository.read(anchor, default_repository=source_config.DEFAULT_REPO)
        reference = promoted_footprint.validate_declared_reference(selection["reference"])
        if selection.get("repository_kind") == "registered":
            if not (root / "registry").exists():
                raise ValueError("Registered promoted-footprint repository requires an initialized registry")
            folder, metadata = promoted_footprint.resolve_registered_promoted_folder(
                selection["repository"], root / "registry", deadline=deadline,
            )
            if metadata["kind"] == "local-promotion":
                requested = selection.get("requested_reference")
                if requested is not None and requested not in {"main", metadata["manifest"]["source_commit"]}:
                    raise ValueError(
                        f"Registered local promoted-footprint folder {folder} is at "
                        f"{metadata['manifest']['source_commit'][:12]}, not requested reference {requested!r}"
                    )
                local_promoted_folder = promoted_footprint.promoted_generation_root(folder, metadata)
                commit = metadata["manifest"]["source_commit"]
                print(f"Selected local promoted footprint {folder} at {commit}", flush=True)
            else:
                origin = harness._git(folder, "remote", "get-url", "origin")
                _, url = harness._github(origin)
                checkout = args.workspace / "source"
                harness._git(
                    args.workspace, "clone", "--no-checkout", "--no-recurse-submodules", "--", str(folder), str(checkout),
                )
                if selection.get("requested_reference") is None:
                    validated_commit = metadata["commit"]
                    harness._git(checkout, "fetch", "--no-tags", "--", str(folder), validated_commit)
                    commit = harness._git(
                        checkout, "rev-parse", "--verify", "--end-of-options", validated_commit + "^{commit}",
                    )
                else:
                    commit = resolve_commit(checkout, reference)
                harness._git(checkout, "remote", "set-url", "origin", url)
                promoted_footprint.validate_promoted_commit(checkout, commit, deadline=deadline)
                print(f"Selected {url} {reference} at {commit}", flush=True)
        else:
            _, url = harness._github(selection["repository"])
            checkout = args.workspace / "source"
            harness._git(args.workspace, "clone", "--no-checkout", "--no-recurse-submodules", "--", url, str(checkout))
            commit = resolve_commit(checkout, reference)
            promoted_footprint.validate_promoted_commit(checkout, commit, deadline=deadline)
            print(f"Selected {url} {reference} at {commit}", flush=True)

    import bootstrap_manager_release
    from source_preparation_process import procutil_module

    procutil_module("owned_process")
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("uv is required")
    with ExitStack() as lease_stack:
        leased_local_folder: Path | None = None
        print("[onboarding] preparing worktree-manager release...", flush=True)
        if local_promoted_folder is not None:
            leased_local_folder, _leased_manifest = lease_stack.enter_context(
                bootstrap_manager_release.lease_local_generation(
                    local_promoted_folder, deadline=deadline, expected_commit=commit,
                )
            )
            footprint = bootstrap_manager_release.prepare_local(
                leased_local_folder, args.workspace / "prepared", Path(uv), deadline,
                expected_commit=commit,
            )
        else:
            assert checkout is not None
            footprint = bootstrap_manager_release.prepare(
                checkout, commit, url.removeprefix("https://github.com/"),
                args.workspace / "prepared", Path(uv), deadline,
            )
        # Keep the executor outside the copyable input. Its dependency source is
        # the same verified local wheel set the incoming application will use.
        executor = args.workspace / "executor"
        shutil.copytree(footprint / "apps" / "worktree-manager", executor)
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in {"GH_TOKEN", "GITHUB_TOKEN", "ARTIFACT_VERIFY_TOKEN"}}
        env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
        print("[onboarding] syncing incoming worktree-manager executor...", flush=True)
        subprocess.run([uv, "sync", "--project", str(executor), "--locked", "--no-dev", "--no-build",
                        "--no-editable", "--python", sys.executable], env=env, check=True, timeout=180)
        python = executor / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if anchor is not None:
            # Inspect the incoming wheel, not the bootstrap checkout. Do not start a
            # partial installation if its Manager cannot perform the next phase.
            require_onboarding(python, env, local_promoted=leased_local_folder is not None)
        command = [str(python), "-I", "-B", "-m", "worktree_manager.application_footprints",
                   str(footprint), "--apps-root", str(root / "apps"), "--apply"]
        if args.stage or anchor is not None:
            command.append("--stage")
        print("[onboarding] installing worktree-manager application...", flush=True)
        subprocess.run(command, env=env, check=True, timeout=1800)
        if anchor is not None:
            (app,) = json.loads((footprint / "footprint.json").read_bytes())["apps"]
            installed = root / "apps" / "worktree-manager" / "versions" / app["version"] / ".venv"
            interpreter = installed / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            source_flags = (
                ["--local-promoted-footprint", str(leased_local_folder)]
                if leased_local_folder is not None
                else ["--source-checkout", str(checkout)]
            )
            handoff = [str(interpreter), "-I", "-B", "-m", "worktree_manager.harness_onboarding",
                       "--root", str(root), "--srcroot", str(args.srcroot), *source_flags,
                       "--source-commit", commit]
            for project, knowledge_url in selections.items():
                name, remote = harness.repository_remote(knowledge_url)
                knowledge = harness.acquire_checkout(args.srcroot.absolute(), args.srcroot.absolute() / name, remote)
                handoff.extend(["--project-companion", project, remote, str(knowledge)])
            if args.stage:
                handoff.append("--stage")
            # The installed preparer still needs release discovery and governed
            # dependency acquisition. Offline mode applies to closed-wheel setup.
            print("[onboarding] handing off suite onboarding to installed worktree-manager...", flush=True)
            with phase(root, "manager-handoff"):
                subprocess.run(handoff, executable=str(interpreter), check=True, timeout=7200)


if __name__ == "__main__":
    main()
