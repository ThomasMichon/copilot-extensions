"""Verify that the finite onboarding entry consumes the persisted checkout."""
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

from worktree_manager import harness_onboarding as onboarding
from worktree_manager import (
    application_footprints, bootstrap_harness, harness_state, registered_suite, runtime_identity,
)


class NonpersistingWriter(ModuleType):
    def write_binding(self, *args: object, **kwargs: object) -> None:
        pass


def check_registered_checkout_readback(tmp_path: Path, case: unittest.TestCase) -> None:
    root = tmp_path / "footprint"
    src = tmp_path / "src"
    harness, companion = src / "control", src / "records"
    for path in (harness, companion):
        path.mkdir(parents=True)
        bootstrap_harness._git(path, "init", "--quiet")
        bootstrap_harness._git(path, "remote", "add", "origin", f"https://github.com/example/{path.name}")
    bootstrap_harness.first_registration(root, src, str(harness))
    remote = "example/records"
    no_write = NonpersistingWriter("nonpersisting_writer")
    with case.assertRaisesRegex(ValueError, "read back"):
        onboarding.bind_companion(root, harness.name, remote, companion, no_write)

    kit = Path(onboarding.__file__).resolve().parent / "_runtime_assets/scripts/runtime-source-tools"
    writer = onboarding._asset(kit / "plugins/harness-knowledge/skills/binding-knowledge/scripts", "binding_yaml")
    assert onboarding.bind_companion(root, harness.name, remote, companion, writer).samefile(companion)
    config = root / "repos" / harness.name / "config.yaml"
    baseline = config.read_bytes(), config.stat().st_mtime_ns
    assert onboarding.bind_companion(root, harness.name, remote, companion, writer).samefile(companion)
    assert (config.read_bytes(), config.stat().st_mtime_ns) == baseline

    for repo, app in ((harness, "agent-bridge"), (companion, "agent-dispatch")):
        settings = repo / ".github" / "copilot" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"enabledPlugins": {app + "@copilot-extensions": True}}), encoding="utf-8")
    onboarding.compose_checkout(harness, companion)
    overlay = harness / ".github" / "copilot" / "settings.local.json"
    assert json.loads(overlay.read_bytes())["enabledPlugins"]["agent-dispatch@copilot-extensions"] is True
    before = overlay.read_bytes(), overlay.stat().st_mtime_ns
    onboarding.compose_checkout(harness, companion)
    assert (overlay.read_bytes(), overlay.stat().st_mtime_ns) == before
    settings = harness / ".copilot-extensions/agent-worktrees/config.yaml"
    settings.parent.mkdir(parents=True)
    settings.write_text("compose_knowledge_plugins: false\n", encoding="utf-8")
    enabled = onboarding.composition_enabled(harness, config, harness.name)
    assert not enabled
    current = json.loads(overlay.read_bytes())
    current["enabledPlugins"]["operator@example"] = False
    overlay.write_text(json.dumps(current), encoding="utf-8")
    onboarding.compose_checkout(harness, companion, enabled=enabled)
    assert json.loads(overlay.read_bytes())["enabledPlugins"] == {"operator@example": False}
    assert harness_state._read_yaml(config, strict=True)["knowledge_repo"] == companion.name
    onboarding.compose_checkout(harness, companion)
    mixed = json.loads(overlay.read_bytes())
    mixed["_agentWorktreesToolPluginOverlay"] = {"project": "foreign"}
    overlay.write_text(json.dumps(mixed), encoding="utf-8")
    before = overlay.read_bytes(), overlay.stat().st_mtime_ns
    with case.assertRaisesRegex(RuntimeError, "registered Git family"):
        onboarding.compose_checkout(harness, companion)
    assert (overlay.read_bytes(), overlay.stat().st_mtime_ns) == before


class BindingTest(unittest.TestCase):
    def test_bind_companion_accepts_existing_git_suffix_and_rejects_different_remote(self) -> None:
        cases = (
            ("example/records", "https://github.com/example/records.git", "https://github.com/other/records.git"),
            (
                "https://dev.azure.com/example/project/_git/records",
                "https://dev.azure.com/example/project/_git/records.git",
                "https://dev.azure.com/other/project/_git/records.git",
            ),
            (
                "https://example.visualstudio.com/project/_git/records",
                "https://example.visualstudio.com/project/_git/records.git",
                "https://other.visualstudio.com/project/_git/records.git",
            ),
        )
        for requested, recorded_with_git, mismatched in cases:
            with self.subTest(requested=requested), TemporaryDirectory() as directory:
                tmp_path = Path(directory)
                root = tmp_path / "footprint"
                src = tmp_path / "src"
                harness, companion = src / "control", src / "records"
                harness.mkdir(parents=True)
                companion.mkdir(parents=True)
                bootstrap_harness._git(harness, "init", "--quiet")
                bootstrap_harness._git(
                    harness, "remote", "add", "origin", "https://github.com/example/control.git",
                )
                bootstrap_harness._git(companion, "init", "--quiet")
                bootstrap_harness._git(companion, "remote", "add", "origin", recorded_with_git)
                bootstrap_harness.first_registration(root, src, str(harness))
                repos_path = root / "registry" / "repos.yaml"
                repos_doc = json.loads(repos_path.read_text(encoding="utf-8"))
                platform_key = harness_state._platform_key()
                repos_doc["repos"]["records"] = {
                    "class": "knowledge",
                    "remote": recorded_with_git,
                    platform_key: str(companion),
                }
                repos_path.write_text(json.dumps(repos_doc), encoding="utf-8")

                class PersistingWriter(ModuleType):
                    def write_binding(
                        self, cfg: Path, _project: str, repo_name: str, *, preserve: bool = True,
                        precondition: object = None,
                    ) -> None:
                        if callable(precondition):
                            precondition()
                        cfg.parent.mkdir(parents=True, exist_ok=True)
                        cfg.write_text(f"knowledge_repo: {repo_name}\n", encoding="utf-8")

                writer = PersistingWriter("persisting_writer")
                bound = onboarding.bind_companion(root, harness.name, requested, companion, writer)
                self.assertTrue(bound.samefile(companion))

                # A genuinely different remote must still fail closed.
                repos_doc["repos"]["records"]["remote"] = mismatched
                repos_path.write_text(json.dumps(repos_doc), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "differs from the selected checkout"):
                    onboarding.bind_companion(root, harness.name, requested, companion, writer)

        # Double .git suffix on GitHub or Azure Repos must not collapse to a different repository.
        self.assertFalse(
            onboarding._same_remote("https://github.com/example/records.git.git", "https://github.com/example/records"),
        )
        self.assertTrue(
            onboarding._same_remote("https://github.com/example/records.git.git", "https://github.com/example/records.git"),
        )
        for azure_base in (
            "https://dev.azure.com/example/project/_git/records",
            "https://example.visualstudio.com/project/_git/records",
        ):
            self.assertFalse(
                onboarding._same_remote(f"{azure_base}.git", f"{azure_base}.git.git", allow_canonical_match=True),
            )
            self.assertFalse(
                onboarding._same_remote(f"{azure_base}.git.git", azure_base, allow_canonical_match=True),
            )
        with TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            root, src = tmp_path / "footprint", tmp_path / "src"
            harness, dotgit_repo = src / "control", src / "records.git"
            for repo_path, origin_url in (
                (harness, "https://github.com/example/control.git"),
                (dotgit_repo, "https://github.com/example/records.git.git"),
            ):
                repo_path.mkdir(parents=True)
                bootstrap_harness._git(repo_path, "init", "--quiet")
                bootstrap_harness._git(repo_path, "remote", "add", "origin", origin_url)
            bootstrap_harness.first_registration(root, src, str(harness))

            class _Writer(ModuleType):
                def write_binding(
                    self, cfg: Path, _project: str, repo_name: str, *, preserve: bool = True,
                    precondition: object = None,
                ) -> None:
                    if callable(precondition):
                        precondition()
                    cfg.parent.mkdir(parents=True, exist_ok=True)
                    cfg.write_text(f"knowledge_repo: {repo_name}\n", encoding="utf-8")

            dotgit_writer = _Writer("dotgit_writer")
            bound = onboarding.bind_companion(
                root, harness.name, "https://github.com/example/records.git.git", dotgit_repo, dotgit_writer,
            )
            self.assertTrue(bound.samefile(dotgit_repo))
            # Re-binding against the just-persisted canonical repos.yaml entry also succeeds.
            bound_again = onboarding.bind_companion(
                root, harness.name, "https://github.com/example/records.git.git", dotgit_repo, dotgit_writer,
            )
            self.assertTrue(bound_again.samefile(dotgit_repo))

    def test_marketplace_opt_out_then_machine_override(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            harness = root / "harness"
            base = harness / ".copilot-extensions/agent-worktrees"
            market = "fixture--0123456789abcdef"
            overlay = base / "marketplaces" / market / "config.yaml"
            overlay.parent.mkdir(parents=True)
            (base / "config.yaml").write_text("compose_knowledge_plugins: true\n", encoding="utf-8")
            overlay.write_text("compose_knowledge_plugins: false\n", encoding="utf-8")
            machine = root / "config.yaml"
            receipt = root / "footprint/marketplaces" / market / "plugins/agent-worktrees/install.json"
            with patch.dict(os.environ, {"COPILOT_EXTENSIONS_CONTEXT": str(receipt)}), patch(
                "worktree_manager._installation_context.resolve_context", return_value={"marketplaceId": market},
            ) as validate:
                self.assertFalse(onboarding.composition_enabled(harness, machine, "example"))
                self.assertEqual(validate.call_args.kwargs["plugin_id"], "agent-worktrees")
                machine.write_text("repos:\n  example:\n    compose_knowledge_plugins: true\n", encoding="utf-8")
                self.assertTrue(onboarding.composition_enabled(harness, machine, "example"))
                validate.side_effect = ValueError("invalid receipt")
                with self.assertRaisesRegex(ValueError, "invalid receipt"):
                    onboarding.composition_enabled(harness, machine, "example")

    def test_setup_has_closed_inputs_and_no_release_credentials(self) -> None:
        keys = ("GH_TOKEN", "GITHUB_TOKEN", "ARTIFACT_VERIFY_TOKEN")
        with patch.dict(os.environ, {k: "fixture" for k in keys}, clear=True), patch.object(
            subprocess, "run", return_value=subprocess.CompletedProcess([], 7),
        ) as child:
            self.assertEqual(onboarding.install_prepared(["--stage"]), 7)
            env = child.call_args.kwargs["env"]
            self.assertTrue(set(keys).isdisjoint(env))
            self.assertEqual(env["UV_OFFLINE"], "1")
            self.assertEqual(env["UV_PYTHON_DOWNLOADS"], "never")
            self.assertTrue(all(os.environ[k] == "fixture" for k in keys))

    def test_malformed_install_footprint_selector_refuses_before_any_effect(self) -> None:
        argv = ["--root", "r", "--srcroot", "s", "--source-checkout", "c", "--source-commit", "0" * 40,
                "--stage", "--frozen-seeds", "1" * 40, "2" * 40]
        refused = ValueError("invalid install footprint selector")
        with patch.object(application_footprints, "install_footprint", side_effect=refused), \
                patch.object(runtime_identity, "running_application_slot",
                             side_effect=AssertionError("effect")), \
                patch.object(subprocess, "run", side_effect=AssertionError("producer")), \
                patch.object(onboarding, "bind_companion", side_effect=AssertionError("binding")):
            with self.assertRaisesRegex(ValueError, "install footprint selector"):
                onboarding.main(argv)

    def test_frozen_onboarding_publishes_applications_only_for_the_new_selector(self) -> None:
        commit, main_seed, dev_seed = "a" * 40, "b" * 40, "c" * 40
        origin = "https://github.com/example/control"
        roster = {"agent-dispatch": ["control"], "worktree-manager": ["control"]}
        for selector, published in ((b"new\n", True), (b"legacy\n", False), (None, False)):
            with self.subTest(selector=selector), TemporaryDirectory() as directory:
                tmp = Path(directory)
                root, selector_path = tmp / "footprint", tmp / "install-footprint"
                slot = root / "apps/worktree-manager/versions/slot"
                slot.mkdir(parents=True)
                (slot / "runtime-source.json").write_text(json.dumps({"source_commit": commit}), encoding="utf-8")
                producer = tmp / "_runtime_assets/scripts/runtime-source-tools/tools/bootstrap_manager_release.py"
                producer.parent.mkdir(parents=True)
                producer.write_text("", encoding="utf-8")
                if selector is not None:
                    selector_path.write_bytes(selector)
                producers: list[list[str]] = []

                def git(_checkout: Path, *args: str) -> str:
                    return origin if args[:2] == ("remote", "get-url") else commit

                def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    producers.append(argv)
                    return subprocess.CompletedProcess(argv, 0)

                with patch.object(sys, "prefix", str(tmp)), \
                        patch.object(onboarding, "__file__", str(tmp / "harness_onboarding.py")), \
                        patch.object(application_footprints, "_selector_path", return_value=selector_path), \
                        patch.object(runtime_identity, "running_application_slot", return_value=slot), \
                        patch.object(bootstrap_harness, "_anchor", side_effect=lambda path: path), \
                        patch.object(bootstrap_harness, "_git", side_effect=git), \
                        patch.object(onboarding, "_asset", return_value=ModuleType("writer")), \
                        patch.object(registered_suite, "registrations", return_value=("control", {})), \
                        patch.object(registered_suite, "required_applications", return_value=roster), \
                        patch.object(registered_suite, "registered_plan", return_value=[]), \
                        patch.object(onboarding, "install_prepared", return_value=0), \
                        patch.object(subprocess, "run", side_effect=run):
                    code = onboarding.main([
                        "--root", str(root), "--srcroot", str(tmp / "src"), "--source-checkout", str(tmp / "control"),
                        "--source-commit", commit, "--stage", "--frozen-seeds", main_seed, dev_seed,
                    ])
                self.assertEqual(code, 0)
                marketplace, suite = producers
                self.assertEqual(marketplace[-1], "--marketplace")
                options = suite[suite.index("--output") + 2:]
                self.assertEqual(options, [
                    "--component", "agent-dispatch", "--component", "worktree-manager",
                    "--frozen-seeds", main_seed, dev_seed, *(["--published-applications"] if published else []),
                ])

    def test_local_promoted_footprint_onboarding_uses_local_producer_without_git(self) -> None:
        from contextlib import contextmanager
        from collections.abc import Iterator

        commit = "a" * 40
        commit_b = "d" * 40
        roster = {"agent-dispatch": ["control"], "worktree-manager": ["control"]}
        with TemporaryDirectory() as directory:
            tmp = Path(directory)
            root, selector_path = tmp / "footprint", tmp / "install-footprint"
            selector_path.write_bytes(b"new\n")
            slot = root / "apps/worktree-manager/versions/slot"
            slot.mkdir(parents=True)
            (slot / "runtime-source.json").write_text(json.dumps({"source_commit": commit}), encoding="utf-8")
            producer = tmp / "_runtime_assets/scripts/runtime-source-tools/tools/bootstrap_manager_release.py"
            producer.parent.mkdir(parents=True)
            producer.write_text("", encoding="utf-8")

            local_dir = tmp / "local-promoted"
            gen = local_dir / "generations" / "gen-001"
            (gen / "apps" / "worktree-manager").mkdir(parents=True)
            (gen / "wheels").mkdir(parents=True)
            gen_manifest = {
                "schema": "copilot-extensions.promoted-footprint",
                "version": 1,
                "kind": "local-promotion",
                "source_commit": commit,
                "source_tree": "b" * 40,
                "apps": ["worktree-manager"],
                "wheels_dir": "wheels",
            }
            (gen / "promoted-footprint.json").write_text(json.dumps(gen_manifest), encoding="utf-8")
            (local_dir / "promoted-footprint.json").write_text(
                json.dumps({
                    **gen_manifest,
                    "generation_dir": "generations/gen-001",
                    "wheels_dir": "generations/gen-001/wheels",
                }),
                encoding="utf-8",
            )

            leased: list[tuple[Path, str]] = []
            fake_local_fs = ModuleType("_local_promoted_footprint_fs")

            @contextmanager
            def fake_lease(folder: Path, gen_dir: str, *, deadline: float) -> Iterator[Path]:
                leased.append((folder, gen_dir))
                yield folder / gen_dir

            setattr(fake_local_fs, "hold_generation_lease", fake_lease)

            def fake_asset(_directory: Path, name: str) -> ModuleType:
                if name == "_local_promoted_footprint_fs":
                    return fake_local_fs
                return ModuleType(name)

            producers: list[list[str]] = []

            def run(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                producers.append(argv)
                if argv[-1] == "--marketplace":
                    # Advance root selector to a newer generation before suite preparation.
                    gen_b = local_dir / "generations" / "gen-002"
                    (gen_b / "apps" / "worktree-manager").mkdir(parents=True)
                    (gen_b / "wheels").mkdir(parents=True)
                    gen_b_manifest = {**gen_manifest, "source_commit": commit_b}
                    (gen_b / "promoted-footprint.json").write_text(json.dumps(gen_b_manifest), encoding="utf-8")
                    (local_dir / "promoted-footprint.json").write_text(
                        json.dumps({
                            **gen_b_manifest,
                            "generation_dir": "generations/gen-002",
                            "wheels_dir": "generations/gen-002/wheels",
                        }),
                        encoding="utf-8",
                    )
                return subprocess.CompletedProcess(argv, 0)

            with patch.object(sys, "prefix", str(tmp)), \
                    patch.object(onboarding, "__file__", str(tmp / "harness_onboarding.py")), \
                    patch.object(application_footprints, "_selector_path", return_value=selector_path), \
                    patch.object(runtime_identity, "running_application_slot", return_value=slot), \
                    patch.object(bootstrap_harness, "_git", side_effect=AssertionError("unexpected git")), \
                    patch.object(onboarding, "_asset", side_effect=fake_asset), \
                    patch.object(registered_suite, "registrations", return_value=("control", {})), \
                    patch.object(registered_suite, "required_applications", return_value=roster), \
                    patch.object(registered_suite, "registered_plan", return_value=[]), \
                    patch.object(onboarding, "install_prepared", return_value=0), \
                    patch.object(subprocess, "run", side_effect=run):
                code = onboarding.main([
                    "--root", str(root), "--srcroot", str(tmp / "src"),
                    "--local-promoted-footprint", str(local_dir),
                    "--source-commit", commit, "--stage",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(leased, [(local_dir, "generations/gen-001")])
            marketplace, suite = producers
            self.assertEqual(
                marketplace[marketplace.index("--local-promoted-footprint") + 1], str(gen),
            )
            self.assertNotIn("--checkout", marketplace)
            self.assertEqual(marketplace[-1], "--marketplace")
            self.assertEqual(
                suite[suite.index("--local-promoted-footprint") + 1], str(gen),
            )
            self.assertNotIn("--checkout", suite)
            options = suite[suite.index("--output") + 2:]
            self.assertEqual(options, [
                "--component", "agent-dispatch", "--component", "worktree-manager",
                "--published-applications",
            ])

            # Commit mismatch fails closed before any producer invocation.
            (slot / "runtime-source.json").write_text(json.dumps({"source_commit": "c" * 40}), encoding="utf-8")
            with patch.object(sys, "prefix", str(tmp)), \
                    patch.object(onboarding, "__file__", str(tmp / "harness_onboarding.py")), \
                    patch.object(application_footprints, "_selector_path", return_value=selector_path), \
                    patch.object(runtime_identity, "running_application_slot", return_value=slot), \
                    patch.object(subprocess, "run", side_effect=AssertionError("unexpected producer")):
                with self.assertRaisesRegex(ValueError, "differs from incoming Manager commit"):
                    onboarding.main([
                        "--root", str(root), "--srcroot", str(tmp / "src"),
                        "--local-promoted-footprint", str(local_dir),
                        "--source-commit", "c" * 40,
                    ])

            # Mutually exclusive flags fail with exit code 2.
            with self.assertRaises(SystemExit) as caught:
                onboarding.main([
                    "--root", str(root), "--srcroot", str(tmp / "src"),
                    "--source-checkout", str(tmp), "--local-promoted-footprint", str(local_dir),
                    "--source-commit", commit,
                ])
            self.assertEqual(caught.exception.code, 2)

    def test_registered_checkout_readback(self) -> None:
        with TemporaryDirectory() as directory:
            check_registered_checkout_readback(Path(directory), self)


if __name__ == "__main__":
    unittest.main()
