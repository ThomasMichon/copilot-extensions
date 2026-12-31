# ruff: noqa: S101

import json
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILLS = PLUGIN_ROOT / "skills"
RUNBOOKS = PLUGIN_ROOT / "runbooks"
FORBIDDEN = (
    "odsp",
    "onedrive",
    "sharepoint",
    "tmi" "chon",
    "owner_user",
    "dotfiles",
    "/workspaces/" + "odsp-web",
)


def _read(name: str) -> str:
    skill_path = SKILLS / name / "SKILL.md"
    if skill_path.is_file():
        return skill_path.read_text(encoding="utf-8")
    runbook_path = RUNBOOKS / name / "RUNBOOK.md"
    assert runbook_path.is_file(), f"Missing skill or runbook: {name}"
    return runbook_path.read_text(encoding="utf-8")


def test_session_start_hooks_use_payload_root_and_fail_open() -> None:
    hooks = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
    session_hooks = hooks["hooks"]["sessionStart"]
    assert session_hooks == []
    assert "bootstrap-check" not in json.dumps(session_hooks)
    assert "register-bridge-provider" not in json.dumps(session_hooks)
    assert "write-session-guidance" not in json.dumps(session_hooks)

def test_provider_management_boundary_stays_explicit() -> None:
    text = _read("codespaces-lifecycle")

    assert "registered **management entry point**" in text
    assert "agent-bridge send codespace:" in text
    assert "catalog argv[0]" not in text
    assert "marketplace-isolation: allow agent-bridge-management" not in text


def test_cleaning_codespaces_skill_contract() -> None:
    text = _read("cleaning-codespaces")
    lowered = text.lower()

    assert "name: cleaning-codespaces" in text
    assert "description:" in text
    assert "clean up codespaces" in lowered
    assert "delete an old codespace" in lowered

    assert "`codespaces-lifecycle` skill owns" in text
    assert "`borrowing-codespaces` skill owns" in text
    assert "provider-neutral safety report" in lowered
    assert "explicit confirmation" in lowered
    assert "optional repository export hook" in lowered
    assert "user's state repo" in lowered
    assert "agent-codespaces finalize <name> --delete" in text
    assert "agent-codespaces mark <name> prunable" in text
    assert "agent-codespaces prune" in text
    assert "agent-containers release <effort-slug>" in text
    assert "catalog argv[0]" not in text

    assert not any(term in lowered for term in FORBIDDEN)


def test_recovering_codespaces_skill_contract() -> None:
    text = _read("recovering-codespaces")
    lowered = text.lower()

    assert "name: recovering-codespaces" in text
    assert "description:" in text
    assert "recover a codespace" in lowered
    assert "rebuild a corrupted codespace" in lowered

    assert "`codespaces-lifecycle` owns" in text
    assert "`agent-bridge` owns" in text
    assert "`borrowing-codespaces` owns" in text
    assert "never-destroy-live-session gate" in lowered
    for phase in (
        "phase 1: preserve",
        "phase 2: audit",
        "phase 3: confirm",
        "phase 4: force-delete",
        "phase 5: recreate",
        "phase 6: bootstrap",
        "phase 7: restore",
    ):
        assert phase in lowered
    assert "agent-codespaces delete <name> --force" in text
    assert "catalog argv[0]" not in text
    assert "<owner/repo>" in text
    assert "configured source-control provider" in lowered

    assert not any(term in lowered for term in FORBIDDEN)
