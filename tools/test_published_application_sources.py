from pathlib import Path
import sys

import pytest

import materialize_source_applications as applications
from test_materialize_source_applications import candidate as candidate, emitted_dispatch as emitted_dispatch

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def test_dispatch_service_binds_its_carried_dispatch_source(candidate: Path, emitted_dispatch: Path) -> None:
    source = candidate / "services" / "dispatch" / "pyproject.toml"
    service = emitted_dispatch.parent / "agent-dispatch-service" / "pyproject.toml"

    original = tomllib.loads(source.read_text(encoding="utf-8"))
    emitted = tomllib.loads(service.read_text(encoding="utf-8"))

    assert original["tool"]["copilot-extensions"]["application-sources"] == {"agent-dispatch": "agent-dispatch"}
    assert not emitted["tool"].get("copilot-extensions", {}).get("application-sources")
    assert emitted["tool"]["uv"]["sources"]["agent-dispatch"] == {"path": "libs/agent-dispatch"}
    assert (service.parent / "libs" / "agent-dispatch" / "pyproject.toml").is_file()


def test_carried_association_refuses_a_different_canonical_source(
    candidate: Path, emitted_dispatch: Path,
) -> None:
    service = candidate / "services" / "dispatch"
    text = (service / "pyproject.toml").read_text(encoding="utf-8").replace(
        'agent-dispatch = "agent-dispatch"', 'agent-dispatch = "agent-pull-requests"',
    )
    with pytest.raises(ValueError, match="carried application agent-dispatch differs from its declared source"):
        applications._close_manifest(
            text, service, candidate, applications._first_party(candidate),
        )
