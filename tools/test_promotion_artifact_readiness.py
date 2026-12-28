"""Pre-merge candidate publication, read-authority availability and merge ordering."""
from __future__ import annotations

import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from _promotion_workflow_test_support import (
    assert_source_owned_boundary, source_owned, source_owned_controller, source_workflow,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import promotion_artifact_readiness as readiness
import promote_release as promotion
import promotion_python_artifacts as artifacts
import publish_python_artifacts as publisher
import artifact_attestation
from test_promotion_python_artifacts import DEV, TREE, _git, _publish_fixture, _write_index
from test_promote_release import no_ambient_git_identity as _identity_fixture, repo as _repo_fixture

repo = _repo_fixture
no_ambient_git_identity = _identity_fixture


@pytest.mark.parametrize(("mode", "writes", "error"), [
    ("primary", 2, None), ("secondary", 2, None), ("already-created", 1, None),
    ("foreign-tag", 1, "owner changed"), ("beyond-budget", 1, "beyond the retry budget"),
    ("forbidden", 1, "Resource not accessible"), ("no-delay", 1, "without a bounded reset"),
    ("forbidden-quota-zero", 1, "Resource not accessible"),
    ("second-throttle", 2, "after .* backoff"), ("timeout", 1, None),
])
def test_release_create_only_retries_an_explicit_bounded_throttle_on_same_owner(
    monkeypatch: pytest.MonkeyPatch, mode: str, writes: int, error: str | None,
) -> None:
    calls: list[list[str]] = []
    waits: list[float] = []
    source = "a" * 40
    tag = f"python-artifacts-{source}"
    now = 1_800_000_000

    def gh(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert 0 < options["timeout"] <= 120
        if "POST" in args:
            assert options["verification"] is False
            assert "repos/example/plugins/releases" in args and "--include" in args
            assert f"tag_name={tag}" in args and f"target_commitish={source}" in args
            assert "prerelease=true" in args and "make_latest=false" in args
            if mode == "timeout":
                raise subprocess.TimeoutExpired(args, options["timeout"])
            if sum("POST" in call for call in calls) == 2 and mode != "second-throttle":
                return subprocess.CompletedProcess(args, 0, "HTTP/2 201\n\n", "")
            if mode in {"forbidden", "forbidden-quota-zero"}:
                headers = (f"X-Ratelimit-Remaining: 0\nX-Ratelimit-Reset: {now + 5}\n"
                           if mode == "forbidden-quota-zero" else "")
                return subprocess.CompletedProcess(args, 1, f"HTTP/2 403\n{headers}\n", "Resource not accessible")
            if mode in {"secondary", "no-delay"}:
                headers = "Retry-After: 7\n" if mode == "secondary" else ""
                return subprocess.CompletedProcess(args, 1, f"HTTP/2 429\n{headers}\n", "secondary rate limit")
            reset = now + (7200 if mode == "beyond-budget" else 5)
            return subprocess.CompletedProcess(
                args, 1, f"HTTP/2 403\nX-Ratelimit-Remaining: 0\nX-Ratelimit-Reset: {reset}\n\n",
                "API rate limit exceeded",
            )
        assert options["verification"] is True and waits
        if "/releases/tags/" in args[-1] and mode == "already-created":
            raw = {"id": 23, "tag_name": tag, "draft": False, "prerelease": True, "assets": []}
        elif "/git/ref/tags/" in args[-1] and mode in {"already-created", "foreign-tag"}:
            raw = {"object": {"type": "commit", "sha": source if mode == "already-created" else "b" * 40}}
        else:
            return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
        return subprocess.CompletedProcess(args, 0, json.dumps(raw), "")

    monkeypatch.setattr(publisher, "_gh", gh)
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "sleep", waits.append)
    monkeypatch.setattr(random, "uniform", lambda *_: 0.5)
    if mode == "timeout":
        with pytest.raises(subprocess.TimeoutExpired):
            readiness._create_candidate_release("example/plugins", tag, source)
    elif error:
        with pytest.raises(artifacts.PromotionArtifactError, match=error):
            readiness._create_candidate_release("example/plugins", tag, source)
    else:
        readiness._create_candidate_release("example/plugins", tag, source)
    posts = [call for call in calls if "POST" in call]
    assert len(posts) == writes
    if writes == 2:
        assert posts[0] == posts[1]
    if mode in {"beyond-budget", "forbidden", "forbidden-quota-zero", "no-delay", "timeout"}:
        assert not waits and len(calls) == 1
    else:
        assert waits == [7.5 if mode == "secondary" else 5.5]


def test_release_creation_and_readiness_share_the_public_github_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory, _ = _publish_fixture(tmp_path, monkeypatch)
    endpoint_calls: list[list[str]] = []
    service = HostedRelease(directory)

    def run(argv: list[str], *, env: dict[str, str], **options: Any) -> subprocess.CompletedProcess[Any]:
        assert argv[0] == "gh" and env["GH_HOST"] == "github.com"
        endpoint_calls.append(argv)
        return service.gh(argv[1:], verification="--include" not in argv and argv[1] == "api",
                          binary=not options["text"])

    monkeypatch.setenv("GH_HOST", "unrelated.example.invalid")
    monkeypatch.setattr(subprocess, "run", run)
    readiness.prepare_artifacts(
        directory, repository="example/plugins", candidate_commit=TREE, dev_head=DEV, repo=tmp_path,
    )
    assert any("POST" in call for call in endpoint_calls)
    assert any("/git/ref/tags/" in " ".join(call) for call in endpoint_calls)
    assert any("/releases/assets/" in " ".join(call) for call in endpoint_calls)


def _pr_profile(jobs: dict[str, Any]) -> str:
    promote = jobs["promote"]
    publication = jobs["publish-python-artifacts"]
    early = promote["outputs"].get("pr_number") == "${{ steps.land.outputs.pr_number }}"
    late = publication.get("outputs", {}).get("pr_number") == "${{ steps.land.outputs.pr_number }}"
    assert early != late, "expected exactly one declared promotion PR owner"
    inactive = promote if late else publication
    assert "pr_number" not in inactive.get("outputs", {}), "unexpected inactive PR output"
    if source_owned(jobs):
        assert_source_owned_boundary(jobs)
        if late:
            from test_promotion_lifecycle_workflow import lifecycle_contract

            lifecycle_contract({"jobs": jobs})
            assert not any(step.get("id") == "land" for step in promote["steps"])
            return "qualified-before-pr"
        assert not any(step.get("id") == "land" for step in publication["steps"])
        return "source-owned-v2"
    assert early and not late, "legacy controllers must retain the early PR owner"
    return "legacy"


def _materializer_git(root: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "--no-replace-objects", *args], cwd=root, env=env,
        capture_output=True, check=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
    ).stdout


def _materializer_controller(root: Path) -> dict[str, Any]:
    workflow: dict[str, Any] = yaml.safe_load((root / ".github/workflows/validate-and-promote.yml").read_text())
    if not source_owned(workflow["jobs"]):
        workflow = yaml.safe_load(_materializer_git(
            root, "show", "refs/remotes/origin/main:.github/workflows/validate-and-promote.yml",
        ))
    return workflow


def _materializer_source(root: Path, destination: Path) -> Path:
    if not source_owned_controller(root):
        return root
    state = json.loads((root / ".github/release-pipeline-state.json").read_text())
    dev = state["last_promotion"]["dev_head"]
    assert isinstance(dev, str) and re.fullmatch(r"[0-9a-f]{40}", dev), "invalid recorded Dev source"
    assert _materializer_git(root, "rev-parse", "--verify", f"{dev}^{{commit}}").decode().strip() == dev
    payload = _materializer_git(
        root, "archive", "--format=tar", dev, "libs", "plugins/agent-machines/pyproject.toml",
    )
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        archive.extractall(destination, filter="data")
    return destination


@pytest.fixture
def generated_materializer_checkout(tmp_path: Path) -> Path:
    root = Path(__file__).resolve().parent.parent
    dev = (
        json.loads((root / ".github/release-pipeline-state.json").read_text())["last_promotion"]["dev_head"]
        if source_owned_controller(root)
        else _materializer_git(root, "rev-parse", "HEAD").decode().strip()
    )
    generated = tmp_path / "generated-checkout"
    _materializer_git(tmp_path, "clone", "--shared", "--no-checkout", str(root), str(generated))
    control = generated / ".github"
    control.mkdir()
    (control / "workflows").mkdir()
    (control / "workflows/validate-and-promote.yml").write_text(
        yaml.safe_dump(_materializer_controller(root)), encoding="utf-8",
    )
    (control / "promotion-control.json").write_text("{}", encoding="utf-8")
    (control / "release-pipeline-state.json").write_text(
        json.dumps({"last_promotion": {"dev_head": dev}}), encoding="utf-8",
    )
    plugin = generated / "plugins/agent-machines"
    plugin.mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(
        '[tool.uv.sources]\nagent-installation-context = { path = "libs/installation-context" }\n',
        encoding="utf-8",
    )
    context = generated / "libs/installation-context"
    context.mkdir(parents=True)
    (context / "installation_context.py").write_bytes(b"GENERATED_BYTES_MUST_NOT_BE_SOURCE\n")
    _materializer_git(generated, "add", "-A")
    _materializer_git(
        generated, "-c", "user.name=Test", "-c", "user.email=test@example.com",
        "commit", "-qm", "generated materialized fixture",
    )
    assert _materializer_git(generated, "rev-parse", "HEAD").decode().strip() != dev
    return generated


def _assert_pinned_materializer(root: Path, tmp_path: Path, helper: str) -> Path | None:
    workflow = _materializer_controller(root)
    source = _materializer_source(root, tmp_path / "validated-dev")
    pin = workflow.get("env", {}).get("RELEASE_HELPERS_SHA")
    if pin is None:
        helper_checkout = next(step["with"] for step in workflow["jobs"]["compose-candidate"]["steps"]
                               if step.get("with", {}).get("path") == "reviewed-helpers")
        assert helper_checkout["ref"] == "${{ needs.gate.outputs.sha }}"
        pin = (
            json.loads((root / ".github/release-pipeline-state.json").read_text())[
                "last_promotion"
            ]["dev_head"] if source_owned_controller(root)
            else _materializer_git(root, "rev-parse", "HEAD").decode().strip()
        )
    assert re.fullmatch(r"[0-9a-f]{40}", pin), "release helpers require an immutable admitted commit"
    if helper == "obsolete":
        pin = "c2caa135dbb5c1d6bbacfee5c48f9b6a0c17d104"
    tools = tmp_path / "reviewed-helpers" / "tools"
    tools.mkdir(parents=True)
    for name in (
        "materialize_main", "materialize_installer_engine", "materialize_launch_wrapper_assets",
        "nested_uv_editable_ref", "uv_editable_ref", "installer_engine_ref",
        "launch_wrapper_assets_ref", "standalone_consumers",
    ):
        (tools / f"{name}.py").write_bytes(_materializer_git(root, "show", f"{pin}:tools/{name}.py"))
    destination = tmp_path / "candidate" / "plugins" / "agent-machines"
    destination.mkdir(parents=True)
    shutil.copyfile(source / "plugins/agent-machines/pyproject.toml", destination / "pyproject.toml")
    script = """
import json
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import materialize_main
root, destination = map(Path, sys.argv[2:])
report = materialize_main.materialize_uv_editable_ref_into(
    source_consumer_dir=root / "plugins/agent-machines",
    dest_consumer_dir=destination,
    canonical_root=root,
    dest_root=destination.parent.parent,
)
print(json.dumps(report))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(tools), str(source), str(destination)],
        cwd=tmp_path, capture_output=True, text=True, check=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
    )
    report = json.loads(result.stdout)
    refusals = [line for line in report if line.startswith("SKIP")]
    if helper == "obsolete":
        assert any("agent-installation-context" in line and "editable = true" in line
                   for line in refusals), report
        return None
    assert report and not refusals, f"pinned release helpers cannot materialize current source: {report}"
    context = destination / "libs/installation-context"
    assert (context / "installation_context.py").read_bytes() == (
        source / "libs/installation-context/installation_context.py"
    ).read_bytes()
    assert 'path = "libs/installation-context"' in (destination / "pyproject.toml").read_text()
    nested = (destination / "libs/installer-readiness/pyproject.toml").read_text()
    assert 'path = "../installation-context"' in nested
    assert "editable" not in nested
    return destination


@pytest.mark.parametrize("helper", ["workflow", "obsolete"])
def test_native_pinned_materializer_expands_current_flat_sources(
    tmp_path: Path, helper: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected: list[str] = []
    read_git = _materializer_git

    def observe(root: Path, *arguments: str) -> bytes:
        if arguments[0] == "show" and ":tools/" in arguments[1]:
            selected.append(arguments[1].split(":", 1)[0])
        return read_git(root, *arguments)

    monkeypatch.setattr(sys.modules[__name__], "_materializer_git", observe)
    _assert_pinned_materializer(Path(__file__).resolve().parent.parent, tmp_path, helper)
    if helper == "obsolete":
        assert selected and set(selected) == {"c2caa135dbb5c1d6bbacfee5c48f9b6a0c17d104"}


def test_source_artifact_builder_accepts_actual_pinned_materializer_output(tmp_path: Path) -> None:
    import build_python_artifacts as builder

    destination = _assert_pinned_materializer(
        Path(__file__).resolve().parent.parent, tmp_path, "workflow",
    )
    assert destination is not None
    libraries = dict(builder.resolve_vendored_libs(destination))
    assert {"installation-context", "installer-readiness"} <= libraries.keys()
    assert all(
        builder.uer.has_canonical_python_sources(path) for path in libraries.values()
    )


@pytest.mark.parametrize("helper", ["workflow", "obsolete"])
def test_native_generated_checkout_replays_unmaterialized_dev(
    tmp_path: Path, generated_materializer_checkout: Path, helper: str,
) -> None:
    _assert_pinned_materializer(generated_materializer_checkout, tmp_path, helper)


@pytest.mark.parametrize("dev", [None, "", "../outside", "f" * 40])
def test_native_generated_checkout_requires_available_recorded_dev(
    tmp_path: Path, generated_materializer_checkout: Path, dev: str | None,
) -> None:
    state = generated_materializer_checkout / ".github/release-pipeline-state.json"
    state.write_text(json.dumps({"last_promotion": {"dev_head": dev}}))
    expected = subprocess.CalledProcessError if dev == "f" * 40 else AssertionError
    with pytest.raises(expected):
        _materializer_source(generated_materializer_checkout, tmp_path / "refused-source")
    assert not (tmp_path / "refused-source").exists()


class HostedRelease:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.tag: str | None = None
        self.target: str | None = None
        self.release: dict[str, Any] | None = None
        self.assets: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.failure: str | None = None

    def gh(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        self.calls.append((argv, kwargs))
        binary = kwargs.get("binary", False)

        def result(payload: Any = "", code: int = 0, error: str = "") -> subprocess.CompletedProcess[Any]:
            if not binary and not isinstance(payload, str):
                payload = json.dumps(payload)
            return subprocess.CompletedProcess(argv, code, payload, error)

        release_path = next(
            (value for value in argv if value.startswith("repos/") and value.endswith("/releases")), None,
        )
        if argv[0] == "api" and "POST" in argv and release_path is not None:
            if self.failure == "create":
                return result(code=1, error="publication unavailable")
            self.tag = next(value.removeprefix("tag_name=") for value in argv if value.startswith("tag_name="))
            self.target = next(value.removeprefix("target_commitish=")
                               for value in argv if value.startswith("target_commitish="))
            self.release = {
                "id": 1, "draft": False, "prerelease": True,
                "tag_name": self.tag, "assets": [],
                "upload_url": (
                    f"https://uploads.github.com/{release_path}/1/assets"
                    "{?name,label}"
                ),
            }
            if self.failure == "tag-race":
                self.target = "f" * 40
            return result()
        if argv[:2] == ["release", "upload"] or argv[0] == "api" and "POST" in argv:
            if argv[0] == "api":
                assert self.release is not None
                path = argv[argv.index("--input") + 1]
                endpoint = self.release["upload_url"].removesuffix("{?name,label}")
                assert argv[-1] == f"{endpoint}?name={Path(path).name}"
                incoming = [path]
            else:
                incoming = argv[argv.index("--repo") + 2:]
            for path in incoming:
                name = Path(path).name
                assert name not in self.assets
                if self.failure == "upload" and name != artifacts.INDEX_NAME:
                    return result(code=1, error="bundle upload unavailable")
                payload = Path(path).read_bytes()
                self.assets[name] = {
                    "id": max((asset["id"] for asset in self.assets.values()), default=0) + 1,
                    "name": name,
                    "state": "uploaded", "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                    "payload": payload, "size": len(payload),
                }
            return result()
        if argv[0] != "api":
            raise AssertionError(argv)
        endpoint = next(value for value in argv[1:] if value.startswith("repos/"))
        if "/git/ref/tags/" in endpoint:
            if self.target is None:
                return result(code=1, error="HTTP 404: Not Found")
            return result({"object": {"type": "commit", "sha": self.target}})
        if "/releases/tags/" in endpoint:
            if self.failure == "permission":
                return result(code=1, error="HTTP 403: Forbidden")
            if self.release is None:
                return result(code=1, error="HTTP 404: Not Found")
            return result(self.release)
        if endpoint.endswith("/assets?per_page=100"):
            pages = [[{key: value for key, value in asset.items() if key != "payload"}]
                     for asset in self.assets.values()]
            return result(pages)
        if "/releases/assets/" in endpoint:
            assert kwargs.get("verification") is True
            assert kwargs.get("binary") is True
            if self.failure == "download":
                return result(code=1, error="HTTP 403: Forbidden")
            asset = next(asset for asset in self.assets.values()
                         if str(asset["id"]) == endpoint.rsplit("/", 1)[1])
            return result(b"tampered" if self.failure == "download-digest" else asset["payload"])
        raise AssertionError(argv)

    @property
    def writes(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[0] == "release" or "POST" in argv]


Hosted = tuple[Path, HostedRelease, dict[str, Any]]


@pytest.fixture
def hosted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hosted:
    directory, _ = _publish_fixture(tmp_path, monkeypatch)
    server = HostedRelease(directory)
    monkeypatch.setattr(publisher, "_gh", server.gh)
    kwargs: dict[str, Any] = dict(
        repository="example/plugins", candidate_commit=TREE, dev_head=DEV, repo=tmp_path,
    )
    return directory, server, kwargs


def test_prepare_uploads_signed_index_and_bundles_then_reads_every_byte_with_read_authority(hosted: Hosted) -> None:
    directory, server, kwargs = hosted
    tag = readiness.prepare_artifacts(directory, **kwargs)
    assert tag == "python-artifacts-" + TREE
    assert server.target == TREE
    assert set(server.assets) == {path.name for path in directory.iterdir()}
    create = server.writes[0]
    assert "prerelease=true" in create and "make_latest=false" in create
    assert all("--clobber" not in argv for argv in server.writes)
    uploads = [argv for argv in server.writes if argv[:2] == ["release", "upload"]]
    assert len(uploads) == 1
    assert set(uploads[0][5:]) == {str(path) for path in directory.iterdir()}
    reads = [argv for argv, options in server.calls if options.get("binary")]
    assert len(reads) == len(server.assets)
    server.calls.clear()
    assert readiness.prepare_artifacts(directory, **kwargs) == tag
    assert not server.writes
    endpoints = [arg for argv, _ in server.calls for arg in argv if arg.startswith("repos/")]
    assert sum("/releases/tags/" in endpoint for endpoint in endpoints) == 2
    assert sum(endpoint.endswith("/assets?per_page=100") for endpoint in endpoints) == 1
    assert sum("/git/ref/tags/" in endpoint for endpoint in endpoints) == 2
    assert sum(options.get("binary", False) for _, options in server.calls) == len(reads)
    assert all(options["timeout"] == 120 for _, options in server.calls if "timeout" in options)


@pytest.mark.parametrize("changed", ["tag", "release"])
def test_prepare_reused_release_refuses_owner_change_after_readback(
    hosted: Hosted, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    directory, server, kwargs = hosted
    readiness.prepare_artifacts(directory, **kwargs)
    downloads = publisher.verify_asset_downloads

    def readback(repository: str, assets: list[tuple[str, int, str]]) -> None:
        downloads(repository, assets)
        if changed == "tag":
            server.target = "f" * 40
        else:
            assert server.release is not None
            server.release = {**server.release, "id": 2}

    monkeypatch.setattr(publisher, "verify_asset_downloads", readback)
    writes = list(server.writes)
    with pytest.raises(artifacts.PromotionArtifactError, match=f"{changed} changed during raw readback"):
        readiness.prepare_artifacts(directory, **kwargs)
    assert server.writes == writes


def test_retry_batches_only_missing_assets_even_when_the_index_is_missing(hosted: Hosted) -> None:
    directory, server, kwargs = hosted
    readiness.prepare_artifacts(directory, **kwargs)
    del server.assets[artifacts.INDEX_NAME]
    writes = len(server.writes)
    readiness.prepare_artifacts(directory, **kwargs)
    assert server.writes[writes:] == [[
        "release", "upload", server.tag, "--repo", kwargs["repository"],
        str(directory / artifacts.INDEX_NAME),
    ]]
    assert set(server.assets) == {path.name for path in directory.iterdir()}


@pytest.mark.parametrize(("effect", "error"), [
    ("complete", None),
    ("incomplete", "candidate artifact publication is incomplete"),
    ("wrong bytes", "downloaded published asset digest mismatch"),
])
def test_upload_timeout_requires_complete_exact_raw_readback(
    hosted: Hosted, monkeypatch: pytest.MonkeyPatch, effect: str, error: str | None,
) -> None:
    directory, server, kwargs = hosted

    def upload_then_timeout(argv: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        result = server.gh(argv, **options)
        if argv[:2] != ["release", "upload"]:
            return result
        if effect == "incomplete":
            del server.assets[artifacts.INDEX_NAME]
        elif effect == "wrong bytes":
            server.assets[artifacts.INDEX_NAME]["payload"] = b"wrong bytes"
        raise subprocess.TimeoutExpired(argv, options["timeout"])

    monkeypatch.setattr(publisher, "_gh", upload_then_timeout)
    if error is None:
        assert readiness.prepare_artifacts(directory, **kwargs) == server.tag
        assert sum(bool(options.get("binary")) for _, options in server.calls) == len(server.assets)
    else:
        with pytest.raises(artifacts.PromotionArtifactError, match=error):
            readiness.prepare_artifacts(directory, **kwargs)
    assert sum(argv[:2] == ["release", "upload"] for argv in server.writes) == 1


@pytest.mark.parametrize("failure", [
    "permission", "create", "tag-race", "upload", "download", "download-digest",
])
def test_premerge_fault_never_returns_a_readiness_receipt(hosted: Hosted, failure: str) -> None:
    directory, server, kwargs = hosted
    server.failure = failure
    with pytest.raises(artifacts.PromotionArtifactError):
        readiness.prepare_artifacts(directory, **kwargs)
    if failure in ("permission", "create", "tag-race"):
        assert not any(argv[:2] == ["release", "upload"] for argv in server.writes)
    if failure == "upload":
        assert set(server.assets) == {artifacts.INDEX_NAME}
        writes = len(server.writes)
        server.failure = None
        readiness.prepare_artifacts(directory, **kwargs)
        retried = server.writes[writes:]
        assert len(retried) == 1
        assert Path(retried[0][-1]).name != artifacts.INDEX_NAME


@pytest.mark.parametrize("mutation", [
    "tag", "draft", "not-prerelease", "missing", "digest", "state", "asset-id", "extra",
    "bytes",
])
def test_postmerge_readiness_check_is_read_only_and_rejects_conflicts(
    hosted: Hosted, mutation: str,
) -> None:
    directory, server, kwargs = hosted
    readiness.prepare_artifacts(directory, **kwargs)
    if mutation == "tag":
        server.target = "d" * 40
    elif mutation == "draft":
        assert server.release is not None
        server.release["draft"] = True
    elif mutation == "not-prerelease":
        assert server.release is not None
        server.release["prerelease"] = False
    elif mutation == "missing":
        server.assets.pop(artifacts.INDEX_NAME)
    elif mutation in ("digest", "state", "asset-id"):
        field, value = {
            "digest": ("digest", "sha256:" + "0" * 64),
            "state": ("state", "new"), "asset-id": ("id", True),
        }[mutation]
        server.assets[artifacts.INDEX_NAME][field] = value
    elif mutation == "extra":
        server.assets["unrelated"] = dict(server.assets[artifacts.INDEX_NAME], name="unrelated")
    else:
        server.failure = "download-digest"
    writes = list(server.writes)
    with pytest.raises(artifacts.PromotionArtifactError):
        readiness.verify_ready_artifacts(directory, **kwargs)
    assert server.writes == writes


def test_source_mismatch_refuses_before_any_release_request(hosted: Hosted) -> None:
    directory, server, kwargs = hosted
    (kwargs["repo"] / "plugins" / "demo" / "src" / "demo" / "__init__.py").write_bytes(b"changed")
    with pytest.raises(artifacts.PromotionArtifactError):
        readiness.prepare_artifacts(directory, **kwargs)
    assert not server.calls


def test_cli_preparation_failure_is_nonzero_and_final_publication_never_repairs_readiness(
    hosted: Hosted, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    directory, server, _ = hosted
    server.failure = "upload"
    args = [
        "--directory", str(directory), "--repository", "example/plugins",
        "--signer-digest", TREE, "--source-digest", TREE, "--source-ref", "refs/heads/main",
        "--candidate-commit", TREE, "--dev-head", DEV,
    ]
    monkeypatch.setattr(publisher, "verify_attestations", lambda *a, **kw: {"schema_version": 1})
    assert publisher.main(["prepare", *args]) == 1
    assert "artifact-ready:" not in capsys.readouterr().out
    writes = list(server.writes)
    assert publisher.main(["publish", *args, "--merged-commit", TREE]) == 1
    assert server.writes == writes


def test_publish_cli_requires_a_nonempty_premerge_identity(hosted: Hosted) -> None:
    directory, server, _ = hosted
    with pytest.raises(SystemExit) as refused:
        publisher.main([
            "publish", "--directory", str(directory), "--repository", "example/plugins",
            "--signer-digest", TREE, "--source-digest", TREE, "--source-ref", "refs/heads/main",
            "--merged-commit", TREE, "--candidate-commit", "", "--dev-head", DEV,
        ])
    assert refused.value.code == 2
    assert not server.calls


def test_binary_read_uses_real_subprocess_bytes_and_read_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "synthetic-write")
    monkeypatch.setenv("ARTIFACT_VERIFY_TOKEN", "synthetic-read")
    run = subprocess.run
    observed: dict[str, Any] = {}

    def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        observed.update(kwargs)
        return run(
            [sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes(range(256)))"],
            **kwargs,
        )

    # publisher re-exports artifact_attestation's _gh and the shared subprocess module.
    monkeypatch.setattr(subprocess, "run", invoke)
    result = artifact_attestation._gh(["api", "synthetic"], verification=True, binary=True, timeout=10)
    assert result.stdout == bytes(range(256))
    assert observed["env"]["GH_TOKEN"] == "synthetic-read"
    assert "ARTIFACT_VERIFY_TOKEN" not in observed["env"]
    assert observed["text"] is False


def test_native_git_candidate_and_nonancestor_squash_bind_the_same_ready_bytes(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as fixture_patches:
        directory, _ = _publish_fixture(repo, fixture_patches)
    main_before = _git(["rev-parse", "HEAD"], repo)
    _git(["add", "plugins"], repo)
    _git(["commit", "-m", "candidate first-party source"], repo)
    candidate = _git(["rev-parse", "HEAD"], repo)
    tree = _git(["rev-parse", "HEAD^{tree}"], repo)
    index = json.loads((directory / artifacts.INDEX_NAME).read_text())
    index.update(
        dev_head=main_before, main_before=main_before,
        content_tree=promotion._tree_excluding_state(tree, repo=repo),
    )
    _write_index(directory, index)
    server = HostedRelease(directory)
    monkeypatch.setattr(publisher, "_gh", server.gh)
    tag = readiness.prepare_artifacts(
        directory, repository="example/plugins", candidate_commit=candidate,
        dev_head=main_before, repo=repo,
    )
    assert tag == "python-artifacts-" + candidate
    merged = _git(["commit-tree", tree, "-p", main_before, "-m", "actual squash"], repo)
    assert not promotion._is_ancestor(candidate, merged, cwd=repo)
    assert publisher.validate_commit_artifacts(
        directory, commit=merged, dev_head=main_before, repo=repo,
    ) == index
    writes = list(server.writes)
    readiness.verify_ready_artifacts(
        directory, repository="example/plugins", candidate_commit=candidate,
        dev_head=main_before, repo=repo,
    )
    assert server.writes == writes
    state = repo / promotion.PIPELINE_STATE_PATH
    state.write_text('{"unexpected": "replacement bookkeeping"}\n')
    _git(["add", promotion.PIPELINE_STATE_PATH], repo)
    changed_tree = _git(["write-tree"], repo)
    changed = _git(["commit-tree", changed_tree, "-p", main_before, "-m", "different state"], repo)
    assert publisher.validate_commit_artifacts(
        directory, commit=changed, dev_head=main_before, repo=repo,
    ) == index
    with pytest.raises(artifacts.PromotionArtifactError, match="complete ready candidate tree"):
        publisher.publish_artifacts(
            directory, repository="example/plugins", merged_commit=changed,
            candidate_commit=candidate, dev_head=main_before, repo=repo,
        )
    assert server.writes == writes


def test_workflow_readiness_precedes_pr_creation_and_pins_the_merge_head() -> None:
    root = Path(__file__).resolve().parent.parent
    jobs = yaml.safe_load(
        (root / ".github" / "workflows" / "validate-and-promote.yml").read_text(),
    )["jobs"]
    profile = _pr_profile(jobs)
    steps = jobs["promote"]["steps"]
    ready = next(step for step in steps if step.get("id") == "ready")
    publication = jobs["publish-python-artifacts"]
    landing_steps = publication["steps"] if profile == "qualified-before-pr" else steps
    land = next(step for step in landing_steps if step.get("id") == "land")
    merger = jobs["merge-promotion"]
    wait = next(step for step in merger["steps"] if step.get("id") == "merged")
    if profile == "qualified-before-pr":
        publish = next(step for step in landing_steps if step.get("id") == "publish")
        assert landing_steps.index(publish) < landing_steps.index(land)
        assert "continue-on-error" not in publication
        assert "continue-on-error" not in land
        assert jobs["qualify-candidate"]["if"] == "needs.promote.outputs.candidate_sha != ''"
        assert "pr_number" not in jobs["promote"]["outputs"]
        assert wait["env"]["PROMOTION_PR"] == (
            "${{ needs.publish-python-artifacts.outputs.pr_number }}"
        )
    else:
        assert steps.index(ready) < steps.index(land)
        assert jobs["promote"]["outputs"]["pr_number"] == "${{ steps.land.outputs.pr_number }}"
        assert land["if"] == "steps.ready.outputs.candidate_pushed == 'true'"
    if source_owned(jobs):
        assert_source_owned_boundary(jobs)
        assert '--repo "$GITHUB_WORKSPACE"' in ready["run"]
        assert "candidate must preserve the admitted pipeline pause state" in ready["run"]
    else:
        assert set(merger["needs"]) == {
            "promote", "materialized-candidate-plan", "materialized-candidate-consumers",
            "materialized-candidate-windows",
        }
        assert re.sub(r"\s+", " ", merger["if"]).strip() == (
            "needs.promote.outputs.pr_number != '' && "
            "needs.materialized-candidate-plan.result == 'success' && "
            "needs.materialized-candidate-consumers.result == 'success' && "
            "needs.materialized-candidate-windows.result == 'success'"
        )
    assert "publish_python_artifacts.py prepare" in ready["run"]
    assert "continue-on-error" not in ready
    assert ready["run"].index("publish_python_artifacts.py prepare") < ready["run"].index(
        'echo "candidate_pushed=true"',
    )
    assert "--auto" not in land["run"] and "--auto" not in wait["run"]
    assert '"--match-head-commit", os.environ["CANDIDATE_SHA"]' in wait["run"]
    assert 'pr["headRefOid"] != os.environ["CANDIDATE_SHA"]' in wait["run"]
    assert ready["env"]["ARTIFACT_VERIFY_TOKEN"] == "${{ github.token }}"
    assert jobs["promote"]["outputs"]["candidate_sha"] == "${{ steps.promote.outputs.candidate_sha }}"
    assert ready["env"]["CANDIDATE_SHA"] == "${{ steps.promote.outputs.candidate_sha }}"
    assert "steps.promote.outputs.candidate_sha != ''" in ready["if"]
    promoter = next(step for step in steps if step.get("id") == "promote")
    assert '--github-output "$GITHUB_OUTPUT"' in promoter["run"]
    assert '--promotion-time "$PROMOTION_TIME"' in promoter["run"]
    if "compose-candidate" in jobs:
        clock = next(step for step in jobs["compose-candidate"]["steps"] if step.get("id") == "freeze")
        assert '--promotion-time "$prepared_at"' in clock["run"]
        assert promoter["env"]["PROMOTION_TIME"] == "${{ needs.compose-candidate.outputs.prepared_at }}"
        assert jobs["compose-candidate"]["outputs"]["prepared_at"] == "${{ steps.freeze.outputs.prepared_at }}"
    else:
        clock = next(step for step in steps if step.get("id") == "candidate-clock")
        assert steps.index(clock) < steps.index(promoter)
    assert "--jq .created_at" in clock["run"] and "run_started_at" not in clock["run"]
    assert "secrets." not in json.dumps(clock)
    assert 'candidate_sha=$(printf' not in ready["run"]
    final = next(step for step in jobs["publish-python-artifacts"]["steps"] if "run" in step
                 and "publish_python_artifacts.py publish" in step["run"])
    assert '--candidate-commit "$CANDIDATE_SHA"' in final["run"]
    assert 'git fetch origin "$CANDIDATE_SHA"' in final["run"]


def test_workflow_pr_profile_refuses_missing_or_ambiguous_ownership() -> None:
    import copy

    root = Path(__file__).resolve().parent.parent
    jobs = yaml.safe_load((root / ".github/workflows/validate-and-promote.yml").read_text())["jobs"]
    profile = _pr_profile(jobs)
    owner = "publish-python-artifacts" if profile == "qualified-before-pr" else "promote"
    other = "promote" if owner == "publish-python-artifacts" else "publish-python-artifacts"
    missing = copy.deepcopy(jobs)
    del missing[owner]["outputs"]["pr_number"]
    with pytest.raises(AssertionError, match="exactly one declared promotion PR owner"):
        _pr_profile(missing)
    ambiguous = copy.deepcopy(jobs)
    ambiguous[other].setdefault("outputs", {})["pr_number"] = "${{ steps.land.outputs.pr_number }}"
    with pytest.raises(AssertionError, match="exactly one declared promotion PR owner"):
        _pr_profile(ambiguous)
    unknown = copy.deepcopy(jobs)
    unknown[other].setdefault("outputs", {})["pr_number"] = "unrecognized PR producer"
    with pytest.raises(AssertionError, match="unexpected inactive PR output"):
        _pr_profile(unknown)


@pytest.mark.parametrize("remote,observed", [
    ("d" * 40 + "\trefs/heads/release/promote-fixture", "d" * 40),
    ("", "missing-ref"),
    ("opaque-sensitive-detail", "malformed-ref"),
    ("opaque-first-result\nopaque-second-result", "multiple-refs"),
])
def test_native_ready_step_refuses_moved_or_deleted_remote_before_publication(
    tmp_path: Path, remote: str, observed: str,
) -> None:
    bash = shutil.which("bash")
    git = shutil.which("git")
    if os.name == "nt" and git:
        candidate = Path(git).resolve().parent.parent / "bin" / "bash.exe"
        bash = str(candidate) if candidate.is_file() else None
    if not bash:
        pytest.skip("native Bash is unavailable")
    root = Path(__file__).resolve().parent.parent
    steps = yaml.safe_load(
        (root / ".github" / "workflows" / "validate-and-promote.yml").read_text(),
    )["jobs"]["promote"]["steps"]
    ready = next(step for step in steps if step.get("id") == "ready")
    call_log, output = tmp_path / "calls", tmp_path / "output"
    script = """
    set -euo pipefail
    git() {
      printf '%s\\n' "$*" >> "$CALL_LOG"
      if [ "$1" != "ls-remote" ]; then exit 91; fi
      if [ -n "$REMOTE_REF" ]; then
        printf '%s\\n' "$REMOTE_REF"
      fi
    }
    """ + ready["run"]
    env = {
        **os.environ, "CANDIDATE_SHA": TREE, "CANDIDATE_BRANCH": "release/promote-fixture",
        "REMOTE_REF": remote, "CALL_LOG": call_log.as_posix(), "GITHUB_OUTPUT": output.as_posix(),
    }
    result = subprocess.run(
        [bash, "--noprofile", "--norc"], input=script, text=True, capture_output=True,
        env=env, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Remote branch does not match the trusted promoter's candidate" in result.stdout
    assert f"Candidate ref verification: expected={TREE} observed={observed}" in result.stdout
    assert "opaque-" not in result.stdout + result.stderr
    assert len(call_log.read_text().splitlines()) == 1
    assert not output.exists()


@pytest.mark.parametrize("candidates,accepted", [
    ([], True),
    ([{"number": 1, "headRefOid": TREE, "isCrossRepository": False, "state": "OPEN"}], True),
    ([{"number": 1, "headRefOid": TREE, "isCrossRepository": False, "state": "MERGED"}], True),
    ([{"number": 1, "headRefOid": DEV, "isCrossRepository": False, "state": "OPEN"}], False),
    ([{"number": 1, "headRefOid": TREE, "isCrossRepository": True, "state": "OPEN"}], False),
    ([{"number": 1, "headRefOid": TREE, "isCrossRepository": False, "state": "CLOSED"}], False),
    ([{"number": True, "headRefOid": TREE, "isCrossRepository": False, "state": "OPEN"}], False),
    ([{}, {}], False), (["invalid"], False),
])
def test_retry_pr_lookup_reuses_only_the_exact_eligible_candidate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    candidates: list[Any], accepted: bool,
) -> None:
    root = Path(__file__).resolve().parent.parent
    jobs = yaml.safe_load(
        (root / ".github" / "workflows" / "validate-and-promote.yml").read_text(),
    )["jobs"]
    profile = _pr_profile(jobs)
    steps = jobs[
        "publish-python-artifacts" if profile == "qualified-before-pr" else "promote"
    ]["steps"]
    land = next(step for step in steps if step.get("id") == "land")
    if profile == "qualified-before-pr":
        from test_promotion_lifecycle_workflow import QualifiedPRLifecycleTests

        harness = QualifiedPRLifecycleTests(
            "test_literal_pr_opening_and_existing_pr_recovery_are_idempotent",
        )
        # setUpClass normally assigns this class attribute, which mypy cannot see.
        setattr(harness, "opening", land["run"])
        rows = [
            {**harness.existing_pr(), **candidate} if isinstance(candidate, dict) else candidate
            for candidate in candidates
        ]
        result, created = harness.open_pr(rows, {
            "CANDIDATE_SHA": TREE, "DEV_SHA": DEV, "SOURCE_RELEASE": f"python-artifacts-{DEV}",
        })
        assert (result.returncode == 0) == accepted, result.stdout + result.stderr
        if accepted:
            assert result.output == f"pr_number={1 if candidates else 456}\n"
            assert created == (not candidates)
        else:
            assert result.output == ""
            assert not created
        return
    code = re.search(r"python - <<'PY'\s*\n(.*?)^PY\s*$", land["run"], re.M | re.S)
    assert code is not None
    monkeypatch.setenv("PR_CANDIDATES", json.dumps(candidates))
    monkeypatch.setenv("CANDIDATE_SHA", TREE)
    if accepted:
        exec(compile(code.group(1), "promotion-pr-lookup", "exec"), {})
        assert capsys.readouterr().out.strip() == ("1" if candidates else "")
    else:
        with pytest.raises(RuntimeError):
            exec(compile(code.group(1), "promotion-pr-lookup", "exec"), {})


def _assert_readiness_ci(jobs: dict[str, Any], *, builder_minutes: int, split_publication: bool) -> None:
    if "unit-tests" in jobs:
        assert set(jobs) == {"checks", "unit-tests", "pr-gate"}
        assert jobs["unit-tests"]["timeout-minutes"] == 5
        assert jobs["unit-tests"]["permissions"] == {"contents": "read", "actions": "read"}
        assert jobs["unit-tests"]["if"] == (
            "github.event_name != 'push' && "
            "(github.event_name != 'pull_request' || github.event.pull_request.state != 'closed')"
        )
        assert set(jobs["pr-gate"]["needs"]) == {"checks", "unit-tests"}
        packet = [
            path.read_text(encoding="utf-8")
            for path in (Path(__file__).resolve().parent / "promotion_unit_tests").glob("test_*.py")
        ]
        for module in ("promotion_artifact_readiness", "promotion_candidate"):
            assert any(re.search(rf"\b{module}\b", text) for text in packet), module
        return
    paths = [
        ".github/workflows/ci.yml", "tools/promotion_artifact_readiness.py",
        "tools/test_promotion_artifact_readiness.py", "tools/test_promotion_candidate_retry.py",
        "tools/promotion_candidate.py",
        "tools/verify_promotion_workflows.py", "tools/test_verify_promotion_workflows.py",
        "tools/tag_promotion.py", "tools/test_tag_promotion.py",
        ".github/workflows/workflow-lockdown-guard.yml",
    ]
    for job_id in ("checks", "windows-python-artifact-builder"):
        steps = jobs[job_id]["steps"]
        detection = next(step for step in steps if step.get("id") == "python-artifact-builder")
        pattern = re.search(r"'(\^\(.+\)\$)'", detection["run"])
        assert pattern is not None
        assert all(re.fullmatch(pattern.group(1), path) for path in paths)
        if job_id == "checks":
            selected = next(
                step for step in steps
                if step.get("name") == "Governed Python artifact build/toolchain-lock guard tests"
            )
            assert selected["if"] == "steps.python-artifact-builder.outputs.run == 'true'"
        else:
            native = jobs["promotion-candidate-windows"]
            assert native["needs"] == job_id
            assert native["if"] == jobs[job_id]["if"]
            assert native["runs-on"] == "windows-latest"
            assert native["timeout-minutes"] == 5
            assert jobs[job_id]["timeout-minutes"] == builder_minutes
            assert "continue-on-error" not in native
            assert jobs[job_id]["outputs"]["run"] == "${{ steps.python-artifact-builder.outputs.run }}"
            assert all(
                step["if"] == "needs.windows-python-artifact-builder.outputs.run == 'true'"
                for step in native["steps"]
            )
            if split_publication:
                publication = jobs["promotion-publication-windows"]
                assert publication["needs"] == job_id
                assert publication["if"] == native["if"]
                assert publication["runs-on"] == "windows-latest"
                assert publication["timeout-minutes"] == 5
                assert "continue-on-error" not in publication
            else:
                assert "promotion-publication-windows" not in jobs
                publication = native
            publication_step = next(
                step for step in publication["steps"]
                if step.get("name") == "Source-owned qualification and publication contracts (Windows)"
            )
            assert publication_step["if"] == (
                "needs.windows-python-artifact-builder.outputs.run == 'true'"
            )
            for name in ("test_publish_candidate_artifacts.py", "test_release_publication_boundary.py"):
                assert f"tools/{name}" in publication_step["run"]
            for gate in ("pr-gate", "promotion-gate"):
                assert "promotion-candidate-windows" in jobs[gate]["needs"]
                assert ("promotion-publication-windows" in jobs[gate]["needs"]) == split_publication
            selected = next(
                step for step in native["steps"]
                if step.get("name") == "Native candidate readiness and retry contracts (Windows)"
            )
            assert not any(
                step.get("name") == selected["name"] for step in steps
            )
            assert "-k 'native or binary_read'" in selected["run"]
            assert "tools/seasoned_uv.py" in selected["run"]
            for name in ("test_verify_promotion_workflows.py", "test_tag_promotion.py"):
                assert f"tools/{name}" in selected["run"]
        for name in ("test_promotion_artifact_readiness.py", "test_promotion_candidate_retry.py"):
            assert f"tools/{name}" in selected["run"]


def test_required_ci_collects_readiness_and_retry_in_their_changed_path_lanes() -> None:
    root = Path(__file__).resolve().parent.parent
    declared = source_workflow(root, "ci.yml")["jobs"]
    _assert_readiness_ci(declared, builder_minutes=10, split_publication=True)


@pytest.mark.parametrize("job_id", ["checks", "unit-tests"])
@pytest.mark.parametrize("event,changed,expected", [
    ("pull_request", "tools/promotion_artifact_readiness.py", "run=true"),
    ("pull_request", "plugins/demo-plugin/README.md", "run=false"),
    ("pull_request", "docs/unrelated.md", "run=false"),
    ("workflow_dispatch", "tools/promotion_artifact_readiness.py", "run=true"),
    ("workflow_dispatch", "docs/unrelated.md", "run=true"),
])
def test_native_source_impact_keeps_units_only_and_manual_selection_conservative(
    repo: Path, tmp_path: Path, job_id: str, event: str, changed: str, expected: str,
) -> None:
    base = _git(["rev-parse", "HEAD"], repo)
    target = repo / changed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed input\n", encoding="utf-8")
    _git(["add", "--", changed], repo)
    _git(["commit", "-qm", "event-scoped input"], repo)
    head = _git(["rev-parse", "HEAD"], repo)
    root = Path(__file__).resolve().parent.parent
    job = source_workflow(root, "ci.yml")["jobs"][job_id]
    assert next(step for step in job["steps"] if step.get("uses") == "actions/checkout@v4")[
        "with"
    ]["fetch-depth"] in (0, "0")
    step = next(step for step in job["steps"]
                if step.get("id") == ("code-impact" if job_id == "checks" else "impact"))
    from _promotion_workflow_test_support import heredoc
    script = heredoc(step["run"]).replace(
        'str(Path("tools").resolve())', repr(str(root / "tools")),
    )
    output = tmp_path / "scope-output"
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "EVENT": event, "BASE": base, "HEAD": head, "GITHUB_OUTPUT": output.as_posix(),
    })
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-"], cwd=repo,
        input=script, text=True, capture_output=True, env=environment, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text().strip() == expected


def test_native_generated_main_impact_uses_recorded_dev_recipe(
    repo: Path, tmp_path: Path, generated_materializer_checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = generated_materializer_checkout
    (generated / ".github/workflows/ci.yml").write_text(
        "name: Preserved Main CI\njobs:\n  metadata:\n    name: metadata\n",
        encoding="utf-8",
    )
    assert "unit-tests" not in yaml.safe_load(
        (generated / ".github/workflows/ci.yml").read_text(),
    )["jobs"]
    tools = generated / "tools"
    tools.mkdir()
    shutil.copyfile(Path(__file__).with_name("promotion_unit_contract.py"), tools / "promotion_unit_contract.py")
    monkeypatch.setitem(globals(), "__file__", str(tools / Path(__file__).name))
    scope = tmp_path / "source-impact"
    scope.mkdir()
    test_native_source_impact_keeps_units_only_and_manual_selection_conservative(
        repo, scope, "unit-tests", "pull_request", "tools/promotion_artifact_readiness.py", "run=true",
    )
