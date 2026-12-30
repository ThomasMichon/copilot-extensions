"""Check early readiness refusals and candidate release readback."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any, TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from test_promotion_artifact_readiness import Hosted

_path = Path(__file__).resolve().parents[1] / "test_promotion_artifact_readiness.py"
_spec = importlib.util.spec_from_file_location("promotion_original_artifact_readiness", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)

hosted = _original.hosted
no_ambient_git_identity = _original.no_ambient_git_identity
_SELECTED = (
    "test_source_mismatch_refuses_before_any_release_request",
    "test_cli_preparation_failure_is_nonzero_and_final_publication_never_repairs_readiness",
    "test_publish_cli_requires_a_nonempty_premerge_identity",
)
for _name in _SELECTED:
    assert _name not in globals(), f"duplicate original readiness control: {_name}"
    globals()[_name] = getattr(_original, _name)


@pytest.mark.parametrize(("effect", "error"), [
    ("release", None),
    ("tag", None),
    ("missing", "candidate release/tag creation was not verified"),
    ("wrong tag", "candidate tag points to a different commit"),
    ("forbidden", "HTTP 403"),
])
def test_preparation_rechecks_only_missing_release_or_tag_after_create(
    hosted: Hosted, monkeypatch: pytest.MonkeyPatch, effect: str, error: str | None,
) -> None:
    directory, server, kwargs = hosted
    waits: list[float] = []
    verified_assets: list[int] = []

    def gh(argv: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        if server.release is not None and argv[0] == "api":
            endpoint = argv[-1]
            is_release = "/releases/tags/" in endpoint
            is_tag = "/git/ref/tags/" in endpoint
            if is_release or is_tag:
                assert options["verification"] is True
            if (is_release and effect == "release" or is_tag and effect == "tag") and not waits:
                return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
            if is_release and effect == "missing":
                return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
            if is_release and effect == "forbidden":
                return subprocess.CompletedProcess(argv, 1, "", "gh: Forbidden (HTTP 403)")
        return server.gh(argv, **options)

    def verify_downloads(repository: str, assets: list[tuple[str, int, str]]) -> None:
        assert repository == kwargs["repository"]
        verified_assets.extend(asset_id for _, asset_id, _ in assets)

    if effect == "wrong tag":
        server.failure = "tag-race"
    monkeypatch.setattr(_original.publisher, "_gh", gh)
    monkeypatch.setattr(_original.publisher, "verify_asset_downloads", verify_downloads)
    monkeypatch.setattr(_original.readiness.time, "sleep", waits.append)
    if error is None:
        assert _original.readiness.prepare_artifacts(directory, **kwargs) == server.tag
        assert waits == [1]
        assert set(server.assets) == {path.name for path in directory.iterdir()}
        assert sorted(verified_assets) == sorted(asset["id"] for asset in server.assets.values())
    else:
        with pytest.raises(_original.artifacts.PromotionArtifactError, match=error):
            _original.readiness.prepare_artifacts(directory, **kwargs)
        assert bool(waits) == (effect == "missing")
        assert not server.assets
        assert not verified_assets
    assert sum("POST" in argv for argv in server.writes) == 1
