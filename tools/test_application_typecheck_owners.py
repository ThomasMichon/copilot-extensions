"""Every declared source application needs a typecheck owner for its apps/<name> output."""
from __future__ import annotations

import json
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
DECLARATIONS = sorted(
    {
        *REPOSITORY.glob("*/application-source.json"),
        *REPOSITORY.glob("services/*/application-source.json"),
        *REPOSITORY.glob("plugins/*/application-source.json"),
    }
)


def test_declared_applications_have_a_typecheck_owner() -> None:
    assert DECLARATIONS, "no application-source.json declarations found"
    projects = {
        project["name"]: project
        for project in json.loads(
            (REPOSITORY / "tools" / "typecheck-projects.json").read_text(encoding="utf-8")
        )["projects"]
    }
    missing = []
    for declaration in DECLARATIONS:
        name = json.loads(declaration.read_text(encoding="utf-8"))["name"]
        owner = projects.get(f"{name}-application")
        if owner is None or owner["include"] != [f"apps/{name}"]:
            missing.append(f"{declaration.relative_to(REPOSITORY).as_posix()} -> apps/{name}")
    assert not missing, f"declared applications without a typecheck owner: {missing}"
