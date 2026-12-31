"""Focused tests for paired harness/knowledge plugin composition."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

import agent_worktrees.__main__ as main
from agent_worktrees import config as cfg
from agent_worktrees import knowledge_plugins as kp
from agent_worktrees import repos as repos_mod
from agent_worktrees import state_root

if TYPE_CHECKING:
    from multiprocessing.synchronize import Barrier


def _concurrent_compose_worker(
    harness_path: str,
    knowledge_path: str,
    iterations: int,
    barrier: Barrier,
) -> None:
    """Spawn-safe overlay writer used on both Windows and POSIX."""
    for _ in range(iterations):
        barrier.wait(timeout=60)
        kp.compose(harness_path, knowledge_path, pair_id="pair-1")


def _write_settings(
    repo: Path, data: dict[str, Any], *, local: bool = False, claude: bool = False
) -> None:
    directory = repo / ".claude" if claude else repo / ".github" / "copilot"
    directory.mkdir(parents=True, exist_ok=True)
    name = "settings.local.json" if local else "settings.json"
    (directory / name).write_text(json.dumps(data), encoding="utf-8")


def _read_overlay(harness: Path) -> dict[str, Any]:
    overlay: dict[str, Any] = json.loads(
        (harness / ".github" / "copilot" / "settings.local.json").read_text(
            encoding="utf-8"
        )
    )
    return overlay


def _config(knowledge_repo: str) -> cfg.Config:
    return cast("cfg.Config", SimpleNamespace(knowledge_repo=knowledge_repo))


def _pair_resolution(
    harness: Path, knowledge: Path, *, knowledge_repo: str = "private"
) -> state_root.StatePair:
    return state_root.StatePair(
        paired=True,
        pair_id="pair-1",
        pair_ref="machine/private/wt-k",
        pair_kind="worktree",
        current=state_root.PairCheckout(
            role="harness",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        sibling=state_root.PairCheckout(
            role="knowledge",
            path=str(knowledge),
            repo=knowledge_repo,
            worktree_id="wt-k",
        ),
    )


def test_paired_compose_uses_knowledge_worktree_and_carries_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness-worktree"
    knowledge = tmp_path / "knowledge-worktree"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "generic": {
                    "source": {"source": "github", "repo": "org/generic"}
                }
            },
            "enabledPlugins": {"base@generic": True},
        },
    )
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                },
                "operator-remote": {
                    "source": {"source": "github", "repo": "me/plugins"}
                },
                "generic": {
                    "source": {"source": "github", "repo": "org/generic"}
                },
            },
            "enabledPlugins": {
                "notes@personal": True,
                "special@operator-remote": True,
                "base@generic": True,
            },
        },
    )
    _write_settings(
        harness,
        {
            "theme": "operator-choice",
            "extraKnownMarketplaces": {
                "unmanaged": {
                    "source": {"source": "github", "repo": "me/unmanaged"}
                }
            },
            "enabledPlugins": {"mine@unmanaged": True},
        },
        local=True,
    )
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config("private")
    )
    overlay = _read_overlay(harness)

    assert summary["paired"] is True
    local_path = overlay["extraKnownMarketplaces"]["personal"]["source"]["path"]
    assert Path(local_path) == (knowledge / ".ai").resolve()
    assert overlay["extraKnownMarketplaces"]["operator-remote"]["source"]["repo"] == (
        "me/plugins"
    )
    assert overlay["enabledPlugins"]["special@operator-remote"] is True
    assert overlay["enabledPlugins"]["notes@personal"] is True
    # Generic base entries stay in settings.json instead of being duplicated.
    assert "generic" not in overlay["extraKnownMarketplaces"]
    assert "base@generic" not in overlay["enabledPlugins"]
    # Unmanaged local data is untouched.
    assert overlay["theme"] == "operator-choice"
    assert overlay["enabledPlugins"]["mine@unmanaged"] is True


def test_compose_excludes_knowledge_self_harness_plugin(tmp_path: Path) -> None:
    """A knowledge repo's own `*-harness` plugin never grafts into the harness.

    It is the knowledge repo's self-referential maintenance surface (same
    convention as `<repo>-harness`),
    not a generically graftable capability -- composing it in could introduce
    an unclassified extra `sessionStart` producer into the harness's session.
    """
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {
                "notes@personal": True,
                "knowledge-harness@personal": True,
            },
        },
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert overlay["enabledPlugins"]["notes@personal"] is True
    assert "knowledge-harness@personal" not in overlay.get("enabledPlugins", {})
    assert summary["excluded_enabled_plugins"] == ["knowledge-harness@personal"]
    assert "knowledge-harness@personal" not in summary["conflicts"]["enabled_plugins"]


def test_compose_preserves_unowned_legacy_self_harness_enable(tmp_path: Path) -> None:
    """Legacy marketplace compatibility does not prove ownership of an enable.

    Exclude the personal contribution without deleting an unreceipted choice.
    """
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {
                "notes@personal": True,
                "knowledge-harness@personal": True,
            },
        },
    )
    # Simulate a pre-fix overlay: no `_agentWorktreesKnowledgePluginOverlay`
    # marker, already carrying the self-harness plugin from an old compose.
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {
                        "source": "directory",
                        "path": (knowledge / ".ai").resolve().as_posix(),
                    }
                }
            },
            "enabledPlugins": {"knowledge-harness@personal": True},
        },
        local=True,
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert overlay["enabledPlugins"]["knowledge-harness@personal"] is True
    assert overlay["enabledPlugins"]["notes@personal"] is True
    assert "knowledge-harness@personal" in summary["excluded_enabled_plugins"]
    assert "knowledge-harness@personal" not in overlay[kp._OVERLAY_KEY]["enabledPlugins"]


def test_repointed_knowledge_retires_old_managed_entries(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    first = tmp_path / "knowledge-one"
    second = tmp_path / "knowledge-two"
    harness.mkdir()
    (first / ".ai").mkdir(parents=True)
    (second / ".ai").mkdir(parents=True)
    _write_settings(
        first,
        {
            "extraKnownMarketplaces": {
                "old": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"old-skill@old": True},
        },
    )
    _write_settings(
        second,
        {
            "extraKnownMarketplaces": {
                "new": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"new-skill@new": True},
        },
    )
    _write_settings(harness, {"editor": "unmanaged"}, local=True)

    kp.compose(harness, first)
    kp.compose(harness, second)
    overlay = _read_overlay(harness)

    assert "old" not in overlay["extraKnownMarketplaces"]
    assert "old-skill@old" not in overlay["enabledPlugins"]
    assert Path(overlay["extraKnownMarketplaces"]["new"]["source"]["path"]) == (
        second / ".ai"
    ).resolve()
    assert overlay["enabledPlugins"]["new-skill@new"] is True
    assert overlay["editor"] == "unmanaged"


def test_same_pair_recompose_converges_advanced_source_and_preserves_unmanaged(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "operator": {
                    "source": {"source": "github", "repo": "example/old"}
                }
            },
            "enabledPlugins": {"old@operator": True},
        },
    )
    _write_settings(
        harness,
        {
            "theme": "unmanaged",
            "enabledPlugins": {"local-choice@example": False},
        },
        local=True,
    )
    kp.compose(
        harness,
        knowledge,
        pair_id="pair-1",
        pair_kind="worktree",
    )

    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "operator": {
                    "source": {"source": "github", "repo": "example/current"}
                }
            },
            "enabledPlugins": {"current@operator": True},
        },
    )
    summary = kp.compose(
        harness,
        knowledge,
        pair_id="pair-1",
        pair_kind="worktree",
    )
    overlay = _read_overlay(harness)

    assert summary["changed"] is True
    assert overlay["extraKnownMarketplaces"]["operator"]["source"]["repo"] == (
        "example/current"
    )
    assert "old@operator" not in overlay["enabledPlugins"]
    assert overlay["enabledPlugins"]["current@operator"] is True
    assert overlay["enabledPlugins"]["local-choice@example"] is False
    assert overlay["theme"] == "unmanaged"


def test_legacy_anchor_overlay_is_adopted_and_repointed_to_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    anchor = tmp_path / "knowledge-anchor"
    worktree = tmp_path / "knowledge-worktree"
    harness.mkdir()
    (anchor / ".ai").mkdir(parents=True)
    (worktree / ".ai").mkdir(parents=True)
    _write_settings(
        anchor,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"stale@personal": True},
        },
    )
    _write_settings(
        worktree,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"current@personal": True},
        },
    )
    # Shape written by the old skill assembler: no ownership marker, anchor
    # path, and a stale enable from the same local marketplace.
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {
                        "source": "directory",
                        "path": (anchor / ".ai").resolve().as_posix(),
                    }
                },
                "unmanaged": {
                    "source": {"source": "github", "repo": "me/plugins"}
                },
            },
            "enabledPlugins": {
                "stale@personal": True,
                "mine@unmanaged": True,
            },
        },
        local=True,
    )

    resolution = _pair_resolution(harness, worktree)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    monkeypatch.setattr(repos_mod, "resolve_path", lambda _name: str(anchor))

    kp.compose_from_pair(
        cwd=harness, config=_config("private")
    )
    overlay = _read_overlay(harness)
    assert Path(
        overlay["extraKnownMarketplaces"]["personal"]["source"]["path"]
    ) == (worktree / ".ai").resolve()
    assert overlay["enabledPlugins"]["stale@personal"] is True
    assert overlay["enabledPlugins"]["current@personal"] is True
    assert overlay["enabledPlugins"]["mine@unmanaged"] is True


def test_markerless_operator_local_marketplace_and_extra_enable_are_preserved(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    operator = tmp_path / "operator-marketplace"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    (operator / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"current@personal": True},
        },
    )
    operator_definition = {
        "source": {
            "source": "directory",
            "path": (operator / ".ai").resolve().as_posix(),
        }
    }
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {"personal": operator_definition},
            "enabledPlugins": {"operator-extra@personal": True},
        },
        local=True,
    )

    # Merely pointing at a possible anchor path is insufficient proof: the
    # anchor's own settings do not declare this marketplace.
    summary = kp.compose(
        harness, knowledge, legacy_knowledge_path=operator
    )
    overlay = _read_overlay(harness)

    assert overlay["extraKnownMarketplaces"]["personal"] == operator_definition
    assert overlay["enabledPlugins"]["operator-extra@personal"] is True
    assert "current@personal" not in overlay["enabledPlugins"]
    assert summary["conflicts"] == {
        "marketplaces": ["personal"],
        "enabled_plugins": [
            "current@personal",
            "operator-extra@personal",
        ],
    }


def test_markerless_legacy_false_disable_is_preserved(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"current@personal": True},
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {
                        "source": "directory",
                        "path": (knowledge / ".ai").resolve().as_posix(),
                    }
                }
            },
            "enabledPlugins": {"current@personal": False},
        },
        local=True,
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert overlay["enabledPlugins"]["current@personal"] is False
    assert summary["conflicts"]["enabled_plugins"] == ["current@personal"]
    assert summary["enabled_plugins"] == []


def test_markerless_legacy_stale_extra_enable_is_preserved(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"current@personal": True},
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {
                        "source": "directory",
                        "path": (knowledge / ".ai").resolve().as_posix(),
                    }
                }
            },
            "enabledPlugins": {
                "current@personal": True,
                "stale@personal": True,
            },
        },
        local=True,
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert overlay["enabledPlugins"]["current@personal"] is True
    assert overlay["enabledPlugins"]["stale@personal"] is True
    assert summary["enabled_plugins"] == ["current@personal"]
    assert summary["conflicts"]["enabled_plugins"] == ["stale@personal"]


def test_marked_overlay_preserves_modified_and_unmanaged_local_namespace(
    tmp_path: Path,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai" / "personal").mkdir(parents=True)
    (knowledge / ".ai" / "other").mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "directory", "path": "./.ai/personal"}
                },
                "other": {
                    "source": {"source": "directory", "path": "./.ai/other"}
                },
            },
            "enabledPlugins": {
                "notes@personal": True,
                "tasks@other": True,
            },
        },
    )

    kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)
    operator_path = (tmp_path / "operator-marketplace").resolve().as_posix()
    overlay["extraKnownMarketplaces"]["personal"]["source"]["path"] = operator_path
    overlay["enabledPlugins"]["tasks@other"] = False
    overlay["enabledPlugins"]["operator-added@other"] = True
    _write_settings(harness, overlay, local=True)

    summary = kp.compose(harness, knowledge, pair_id="pair-1")
    overlay = _read_overlay(harness)

    assert overlay["extraKnownMarketplaces"]["personal"]["source"]["path"] == (
        operator_path
    )
    assert overlay["enabledPlugins"]["tasks@other"] is False
    assert overlay["enabledPlugins"]["operator-added@other"] is True
    assert summary["conflicts"]["marketplaces"] == ["personal"]
    assert summary["conflicts"]["enabled_plugins"] == [
        "notes@personal",
        "tasks@other",
    ]


def test_unmanaged_collision_is_preserved(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "knowledge/plugins"}}
            },
            "enabledPlugins": {"skill@mine": True},
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "local/override"}}
            },
            "enabledPlugins": {"skill@mine": False},
        },
        local=True,
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)
    assert overlay["extraKnownMarketplaces"]["mine"]["source"]["repo"] == (
        "local/override"
    )
    assert overlay["enabledPlugins"]["skill@mine"] is False
    assert summary["conflicts"]["marketplaces"] == ["mine"]
    assert summary["conflicts"]["enabled_plugins"] == ["skill@mine"]


def test_knowledge_true_overrides_harness_committed_opt_in_false(tmp_path: Path) -> None:
    """A harness plugin shipped `defaultEnabled: false` (opt-in) is exactly what
    a knowledge repo's own `true` should be able to turn on -- that's the whole
    point of an opt-in flag (see AGENTS.md / CONTRIBUTING.md capability-design
    principles). This must compose cleanly, not be dropped as a conflict."""
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "odsp-web-harness": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {
                "generating-weekly-updates@odsp-web-harness": False,
            },
        },
    )
    _write_settings(
        knowledge,
        {
            "enabledPlugins": {
                "generating-weekly-updates@odsp-web-harness": True,
            },
        },
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert (
        overlay["enabledPlugins"]["generating-weekly-updates@odsp-web-harness"]
        is True
    )
    assert summary["conflicts"]["enabled_plugins"] == []
    assert summary["enabled_plugins"] == [
        "generating-weekly-updates@odsp-web-harness"
    ]


def test_knowledge_true_does_not_duplicate_harness_committed_true(tmp_path: Path) -> None:
    """A plugin already `true` in the harness's own committed settings needs no
    duplicate entry in the overlay, and is not reported as a conflict either."""
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "odsp-web-harness": {
                    "source": {"source": "directory", "path": "./.ai"}
                }
            },
            "enabledPlugins": {"ownership-insights@odsp-web-harness": True},
        },
    )
    _write_settings(
        knowledge,
        {"enabledPlugins": {"ownership-insights@odsp-web-harness": True}},
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert "ownership-insights@odsp-web-harness" not in overlay.get(
        "enabledPlugins", {}
    )
    assert summary["conflicts"]["enabled_plugins"] == []
    assert summary["enabled_plugins"] == []


def test_claude_local_marketplace_and_disable_are_conflicts(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "remote": {
                    "source": {"source": "github", "repo": "knowledge/plugins"}
                },
                "personal": {
                    "source": {"source": "directory", "path": "./.ai"}
                },
            },
            "enabledPlugins": {
                "remote-skill@remote": True,
                "local-skill@personal": True,
            },
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "remote": {
                    "source": {"source": "github", "repo": "operator/plugins"}
                }
            },
            "enabledPlugins": {"local-skill@personal": False},
        },
        local=True,
        claude=True,
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert "remote" not in overlay.get("extraKnownMarketplaces", {})
    assert overlay["extraKnownMarketplaces"]["personal"]["source"]["path"] == (
        knowledge / ".ai"
    ).resolve().as_posix()
    assert "local-skill@personal" not in overlay.get("enabledPlugins", {})
    assert summary["conflicts"]["marketplaces"] == ["remote"]
    assert summary["conflicts"]["enabled_plugins"] == [
        "local-skill@personal",
        "remote-skill@remote",
    ]


def test_native_committed_settings_override_claude_local_conflicts(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    desired = {"source": {"source": "github", "repo": "knowledge/plugins"}}
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {"mine": desired},
            "enabledPlugins": {"skill@mine": True},
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "claude/plugins"}}
            },
            "enabledPlugins": {"skill@mine": False},
        },
        local=True,
        claude=True,
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {"mine": desired},
            "enabledPlugins": {"skill@mine": True},
        },
    )

    summary = kp.compose(harness, knowledge)

    assert summary["conflicts"] == {
        "marketplaces": [],
        "enabled_plugins": [],
    }
    assert summary["count"] == 0


def test_harness_committed_marketplace_collision_still_allows_opt_in_override(
    tmp_path: Path,
) -> None:
    """A knowledge-repo marketplace redeclaration that merely collides with the
    harness's own *committed* marketplace name (no operator/native override
    involved) must not block that marketplace's `name@...` enabledPlugins
    overrides -- the harness's committed marketplace definition unambiguously
    wins, and the plugin's own opt-in `false` -> knowledge `true` override
    logic should still apply undisturbed.
    """
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"skill@mine": False},
        },
    )
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "stale/redeclare"}}
            },
            "enabledPlugins": {"skill@mine": True},
        },
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert overlay["enabledPlugins"]["skill@mine"] is True
    assert "mine" not in overlay.get("extraKnownMarketplaces", {})
    assert summary["conflicts"] == {"marketplaces": [], "enabled_plugins": []}
    assert summary["harness_owned_marketplaces"] == ["mine"]
    assert summary["enabled_plugins"] == ["skill@mine"]


def test_operator_local_marketplace_collision_still_blocks_override(
    tmp_path: Path,
) -> None:
    """Unlike a purely committed-tier collision, a collision where the
    operator's own local/native settings.local.json also redefines the
    marketplace remains a genuine, unresolved conflict and must still block
    that marketplace's enabledPlugins overrides.
    """
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"skill@mine": False},
        },
    )
    _write_settings(
        harness,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "operator/override"}}
            },
        },
        local=True,
    )
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "mine": {"source": {"source": "github", "repo": "stale/redeclare"}}
            },
            "enabledPlugins": {"skill@mine": True},
        },
    )

    summary = kp.compose(harness, knowledge)
    overlay = _read_overlay(harness)

    assert "skill@mine" not in overlay.get("enabledPlugins", {})
    assert summary["conflicts"]["marketplaces"] == ["mine"]
    assert summary["conflicts"]["enabled_plugins"] == ["skill@mine"]
    assert summary["harness_owned_marketplaces"] == []


def test_unpaired_resolution_is_successful_noop_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolution = state_root.StatePair(
        paired=False, error="current directory is not a tracked worktree"
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    summary = kp.compose_from_pair(
        cwd=tmp_path, config=_config("private")
    )
    assert summary == {
        "action": "no-op",
        "paired": False,
        "retired": False,
        "changed": False,
        "pair_error": "current directory is not a tracked worktree",
    }
    assert not (tmp_path / ".github" / "copilot" / "settings.local.json").exists()


def test_stale_pair_retires_exact_managed_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="pair-1", pair_kind="worktree")
    resolution = state_root.StatePair(
        paired=True,
        pair_id="pair-1",
        current=state_root.PairCheckout(
            role="harness",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        error="paired sibling 'machine/private/wt-k' has no local record",
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config("private")
    )
    assert summary["action"] == "retired"
    assert summary["pair_error"] == (
        "paired sibling 'machine/private/wt-k' has no local record"
    )
    assert summary["retired_entries"] == {
        "marketplaces": ["personal"],
        "enabled_plugins": ["notes@personal"],
    }
    assert summary["file_removed"] is True
    assert not (harness / ".github" / "copilot" / "settings.local.json").exists()
    assert (
        kp.compose_from_pair(
            cwd=harness, config=_config("private")
        )["action"]
        == "no-op"
    )


def test_removed_pair_retires_overlay_only_for_tracked_stateless_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="removed-pair", pair_kind="worktree")
    resolution = state_root.StatePair(
        paired=False,
        current=state_root.PairCheckout(
            role="",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        error="worktree 'wt-h' is not paired",
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    config = SimpleNamespace(
        knowledge_repo="private",
        repos={"harness": SimpleNamespace(stateless=True)},
    )

    summary = kp.compose_from_pair(cwd=harness, config=cast("cfg.Config", config))
    assert summary["action"] == "retired"
    assert summary["pair_error"] == "worktree 'wt-h' is not paired"
    assert summary["file_removed"] is True


@pytest.mark.parametrize(
    ("binding", "knowledge_repo", "message"),
    [
        ("new-private", "old-private", "no longer matches"),
        ("", "private", "non-empty live knowledge_repo binding"),
    ],
)
def test_mismatch_or_unbound_pair_retires_managed_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
    knowledge_repo: str,
    message: str,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge-old"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="pair-1", pair_kind="worktree")
    resolution = _pair_resolution(
        harness, knowledge, knowledge_repo=knowledge_repo
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config(binding)
    )
    assert summary["action"] == "retired"
    assert message in summary["pair_error"]
    assert summary["file_removed"] is True


@pytest.mark.parametrize(
    ("binding", "knowledge_repo", "message"),
    [
        ("", "private", "non-empty live knowledge_repo binding"),
        ("private", "", "no repo identity"),
    ],
)
def test_pair_requires_live_binding_and_knowledge_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: str,
    knowledge_repo: str,
    message: str,
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    resolution = _pair_resolution(
        harness, knowledge, knowledge_repo=knowledge_repo
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config(binding)
    )
    assert summary["action"] == "no-op"
    assert message in summary["pair_error"]
    assert not (harness / ".github" / "copilot" / "settings.local.json").exists()


def test_compose_from_pair_disabled_withholds_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`compose_knowledge_plugins: false` withholds composition entirely.

    The pair remains valid (`paired: True`) -- only plugin grafting is
    skipped -- since state-root/knowledge binding is a separate concern.
    """
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    config = SimpleNamespace(
        knowledge_repo="private",
        repos={"harness": SimpleNamespace(compose_knowledge_plugins=False)},
    )

    summary = kp.compose_from_pair(cwd=harness, config=cast("cfg.Config", config))

    assert summary["action"] == "disabled"
    assert summary["paired"] is True
    assert not (harness / ".github" / "copilot" / "settings.local.json").exists()


def test_compose_from_pair_disabled_retires_prior_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turning the toggle off after a prior compose retires what it added."""
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    (knowledge / ".ai").mkdir(parents=True)
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "directory", "path": "./.ai"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="pair-1", pair_kind="worktree")
    assert (
        "notes@personal"
        in _read_overlay(harness).get("enabledPlugins", {})
    )

    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    config = SimpleNamespace(
        knowledge_repo="private",
        repos={"harness": SimpleNamespace(compose_knowledge_plugins=False)},
    )

    summary = kp.compose_from_pair(cwd=harness, config=cast("cfg.Config", config))

    assert summary["action"] == "disabled"
    assert summary["changed"] is True
    # Emptied overlay content is removed entirely, same as other retirement
    # paths (e.g. `_retire_invalid_pair_overlay`) -- nothing left to carry
    # `notes@personal` (or anything else) forward.
    assert not (harness / ".github" / "copilot" / "settings.local.json").exists()


def test_stale_retirement_preserves_modified_managed_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="pair-1", pair_kind="worktree")
    overlay = _read_overlay(harness)
    operator_value = {
        "source": {"source": "github", "repo": "operator/replacement"}
    }
    overlay["extraKnownMarketplaces"]["personal"] = operator_value
    overlay["theme"] = "operator-choice"
    _write_settings(harness, overlay, local=True)
    resolution = state_root.StatePair(
        paired=True,
        pair_id="pair-1",
        current=state_root.PairCheckout(
            role="harness",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        error="paired sibling disappeared",
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config("private")
    )
    overlay = _read_overlay(harness)
    assert summary["action"] == "retired"
    assert summary["preserved_modified"]["marketplaces"] == ["personal"]
    assert overlay["extraKnownMarketplaces"]["personal"] == operator_value
    assert overlay["theme"] == "operator-choice"
    assert "notes@personal" not in overlay.get("enabledPlugins", {})
    assert "_agentWorktreesKnowledgePluginOverlay" not in overlay


def test_unpaired_harness_does_not_retire_anchor_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge-anchor"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge)
    before = _read_overlay(harness)
    resolution = state_root.StatePair(
        paired=False,
        current=state_root.PairCheckout(
            role="harness",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        error="worktree 'wt-h' is not paired",
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    summary = kp.compose_from_pair(
        cwd=harness, config=_config("private")
    )
    assert summary["action"] == "no-op"
    assert summary["retired"] is False
    assert _read_overlay(harness) == before


def test_stale_pair_with_malformed_overlay_is_hard_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    output.write_text("{ malformed", encoding="utf-8")
    resolution = state_root.StatePair(
        paired=True,
        pair_id="pair-1",
        current=state_root.PairCheckout(
            role="harness",
            path=str(harness),
            repo="harness",
            worktree_id="wt-h",
        ),
        error="paired sibling disappeared",
    )
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    with pytest.raises(kp.KnowledgePluginError, match="cannot read existing"):
        kp.compose_from_pair(
            cwd=harness, config=_config("private")
        )
    assert output.read_text(encoding="utf-8") == "{ malformed"


def test_config_load_failure_preserves_pair_owned_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {"source": {"source": "github", "repo": "me/plugins"}}
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    kp.compose(harness, knowledge, pair_id="pair-1", pair_kind="worktree")
    output = harness / ".github" / "copilot" / "settings.local.json"
    before = output.read_bytes()
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    def _fail_config(*_args: object, **_kwargs: object) -> None:
        raise OSError("config denied")

    monkeypatch.setattr(cfg, "load_config", _fail_config)

    with pytest.raises(kp.KnowledgePluginError, match="config denied"):
        kp.compose_from_pair(cwd=harness)
    assert output.read_bytes() == before


def test_cli_json_distinguishes_safe_noop_from_unsanitized_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    safe = {
        "action": "no-op",
        "paired": False,
        "retired": False,
        "changed": False,
        "pair_error": "ordinary repo is not paired",
    }
    monkeypatch.setattr(kp, "compose_from_pair", lambda **_kwargs: safe)
    assert main.cmd_knowledge_dispatch(["compose-plugins", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == safe

    def _fail(**_kwargs: object) -> None:
        raise kp.KnowledgePluginError("unsafe malformed overlay")

    monkeypatch.setattr(kp, "compose_from_pair", _fail)
    assert main.cmd_knowledge_dispatch(["compose-plugins", "--json"]) == 3
    assert json.loads(capsys.readouterr().out) == {
        "action": "error",
        "paired": False,
        "sanitized": False,
        "error": "unsafe malformed overlay",
    }


def test_pair_config_loads_by_harness_record_for_bare_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)
    monkeypatch.setattr(cfg, "project_dir", lambda name: tmp_path / f".{name}")
    loaded_paths: list[Path] = []

    def _load(path: Path) -> SimpleNamespace:
        loaded_paths.append(path)
        return SimpleNamespace(knowledge_repo="private")

    monkeypatch.setattr(cfg, "load_config", _load)

    pair = kp.resolve_pair(cwd=harness)
    assert pair.harness_path == harness.resolve()
    assert loaded_paths == [tmp_path / ".harness" / "config.yaml"]


def test_existing_malformed_local_settings_are_never_replaced(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    output.write_text("{ malformed", encoding="utf-8")
    knowledge.mkdir()

    with pytest.raises(kp.KnowledgePluginError, match="cannot read existing"):
        kp.compose(harness, knowledge)
    assert output.read_text(encoding="utf-8") == "{ malformed"


def test_explicit_compose_rejects_identical_checkout_paths_before_reading(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "checkout"
    source = checkout / ".github" / "copilot" / "settings.json"
    source.parent.mkdir(parents=True)
    source.write_text("{ malformed", encoding="utf-8")

    with pytest.raises(
        kp.KnowledgePairIntegrityError, match="resolve to the same path"
    ):
        kp.compose(checkout, checkout / ".." / "checkout")

    assert source.read_text(encoding="utf-8") == "{ malformed"
    assert not (source.parent / "settings.local.json").exists()


def test_pair_rejects_identical_checkout_paths_without_retiring_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "checkout"
    output = checkout / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)
    resolution = _pair_resolution(checkout, checkout / ".." / "checkout")
    monkeypatch.setattr(state_root, "resolve_pair", lambda *_a, **_k: resolution)

    with pytest.raises(
        kp.KnowledgePairIntegrityError, match="resolve to the same path"
    ):
        kp.compose_from_pair(
            cwd=checkout, config=_config("private")
        )

    assert output.read_bytes() == before


@pytest.mark.parametrize(
    "relative_path",
    [
        Path(".claude/settings.json"),
        Path(".claude/settings.local.json"),
        Path(".github/copilot/settings.json"),
        Path(".github/copilot/settings.local.json"),
    ],
)
def test_malformed_knowledge_source_tier_preserves_overlay(
    tmp_path: Path, relative_path: Path
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    source = knowledge / relative_path
    source.parent.mkdir(parents=True)
    source.write_text("{ malformed", encoding="utf-8")
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)

    with pytest.raises(kp.KnowledgePluginError, match="knowledge source settings"):
        kp.compose(harness, knowledge)

    assert output.read_bytes() == before


def test_unreadable_knowledge_source_preserves_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    source = knowledge / ".github" / "copilot" / "settings.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}", encoding="utf-8")
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)
    original_read_text = Path.read_text

    def _read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == source:
            raise PermissionError("denied")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read_text)

    with pytest.raises(kp.KnowledgePluginError, match="denied"):
        kp.compose(harness, knowledge)

    assert output.read_bytes() == before


@pytest.mark.parametrize("source_kind", ["directory", "local"])
@pytest.mark.parametrize("raw_path", [None, 42, " \t"])
def test_invalid_local_marketplace_path_preserves_overlay(
    tmp_path: Path, source_kind: str, raw_path: object
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    source = knowledge / ".github" / "copilot" / "settings.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "personal": {
                        "source": {"source": source_kind, "path": raw_path}
                    }
                },
                "enabledPlugins": {"notes@personal": True},
            }
        ),
        encoding="utf-8",
    )
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)

    with pytest.raises(
        kp.KnowledgePluginError, match=r"source.path.*non-empty string"
    ):
        kp.compose(harness, knowledge)

    assert output.read_bytes() == before


@pytest.mark.parametrize(
    "source_definition",
    [
        None,
        [],
        {},
        {"source": None},
        {"source": " \t"},
    ],
)
def test_invalid_marketplace_source_shape_preserves_overlay(
    tmp_path: Path, source_definition: object
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    source = knowledge / ".github" / "copilot" / "settings.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    "personal": {"source": source_definition}
                },
                "enabledPlugins": {"notes@personal": True},
            }
        ),
        encoding="utf-8",
    )
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)

    with pytest.raises(kp.KnowledgePluginError, match="marketplace 'personal'"):
        kp.compose(harness, knowledge)

    assert output.read_bytes() == before


def test_malformed_legacy_source_preserves_markerless_overlay(tmp_path: Path) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    legacy = tmp_path / "legacy"
    harness.mkdir()
    knowledge.mkdir()
    source = legacy / ".claude" / "settings.json"
    source.parent.mkdir(parents=True)
    source.write_text("{ malformed", encoding="utf-8")
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)

    with pytest.raises(
        kp.KnowledgePluginError, match="legacy knowledge source settings"
    ):
        kp.compose(harness, knowledge, legacy_knowledge_path=legacy)

    assert output.read_bytes() == before


@pytest.mark.parametrize(
    "relative_path",
    [
        Path(".claude/settings.local.json"),
        Path(".github/copilot/settings.json"),
    ],
)
def test_malformed_harness_source_tier_preserves_overlay(
    tmp_path: Path, relative_path: Path
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    source = harness / relative_path
    source.parent.mkdir(parents=True)
    source.write_text("{ malformed", encoding="utf-8")
    output = harness / ".github" / "copilot" / "settings.local.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    before = b'{"operator": "unchanged"}\n'
    output.write_bytes(before)

    with pytest.raises(kp.KnowledgePluginError, match="harness source settings"):
        kp.compose(harness, knowledge)

    assert output.read_bytes() == before


def test_main_explicit_paths_compose_from_neutral_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    neutral = tmp_path / "neutral"
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    neutral.mkdir()
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": {
                "personal": {
                    "source": {"source": "github", "repo": "me/plugins"}
                }
            },
            "enabledPlugins": {"notes@personal": True},
        },
    )
    monkeypatch.chdir(neutral)

    rc = main.main(
        [
            "knowledge",
            "compose-plugins",
            "--harness-path",
            str(harness),
            "--knowledge-path",
            str(knowledge),
            "--json",
        ]
    )

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["action"] == "composed"
    assert _read_overlay(harness)["enabledPlugins"]["notes@personal"] is True


def test_main_neutral_cwd_pair_mode_activates_path_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    neutral = tmp_path / "neutral"
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    neutral.mkdir()
    harness.mkdir()
    knowledge.mkdir()
    _write_settings(knowledge, {"enabledPlugins": {"notes@personal": True}})
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.chdir(neutral)

    def _git_toplevel(path: Path) -> Path:
        assert path == harness
        return harness

    monkeypatch.setattr(main, "_git_toplevel", _git_toplevel)
    monkeypatch.setattr(main, "_reverse_lookup_project", lambda _anchor: "harness")

    def _resolve(
        config: cfg.Config | None = None, *, cwd: str | None = None
    ) -> state_root.StatePair:
        assert cfg.active_project() == "harness"
        assert cwd is not None
        assert Path(cwd) == harness
        return resolution

    monkeypatch.setattr(state_root, "resolve_pair", _resolve)
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *_a, **_k: SimpleNamespace(knowledge_repo="private"),
    )

    rc = main.main(
        ["knowledge", "compose-plugins", "--cwd", str(harness), "--json"]
    )

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["paired"] is True
    assert cfg.active_project() == "harness"


def test_main_default_pair_mode_activates_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.chdir(harness)

    def _git_toplevel(path: Path) -> Path:
        assert path == harness
        return harness

    monkeypatch.setattr(main, "_git_toplevel", _git_toplevel)
    monkeypatch.setattr(main, "_reverse_lookup_project", lambda _anchor: "harness")

    def _resolve(
        config: cfg.Config | None = None, *, cwd: str | None = None
    ) -> state_root.StatePair:
        assert cfg.active_project() == "harness"
        assert cwd is not None
        assert Path(cwd) == harness
        return resolution

    monkeypatch.setattr(state_root, "resolve_pair", _resolve)
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *_a, **_k: SimpleNamespace(knowledge_repo="private"),
    )

    rc = main.main(["knowledge", "compose-plugins", "--json"])

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["paired"] is True
    assert cfg.active_project() == "harness"


def test_knowledge_no_project_surface_preserves_explicit_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    resolution = _pair_resolution(harness, knowledge)
    monkeypatch.setattr(
        main, "_resolve_active_project", lambda _name: ("launcher-project", None)
    )

    def _resolve(
        config: cfg.Config | None = None, *, cwd: str | None = None
    ) -> state_root.StatePair:
        assert cfg.active_project() == "launcher-project"
        return resolution

    monkeypatch.setattr(state_root, "resolve_pair", _resolve)
    monkeypatch.setattr(
        cfg,
        "load_config",
        lambda *_a, **_k: SimpleNamespace(knowledge_repo="private"),
    )

    rc = main.main(
        [
            "--project",
            "launcher-project",
            "knowledge",
            "compose-plugins",
            "--cwd",
            str(harness),
            "--json",
        ]
    )

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["paired"] is True
    assert cfg.active_project() == "launcher-project"


def test_concurrent_compose_is_cross_process_atomic(tmp_path: Path) -> None:
    import multiprocessing as mp

    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    knowledge.mkdir()
    marketplaces = {
        f"market-{index}": {
            "source": {
                "source": "github",
                "repo": f"owner/plugins-{index}",
            }
        }
        for index in range(200)
    }
    enabled = {
        f"skill-{index}@market-{index}": True
        for index in range(200)
    }
    _write_settings(
        knowledge,
        {
            "extraKnownMarketplaces": marketplaces,
            "enabledPlugins": enabled,
        },
    )
    _write_settings(
        harness,
        {"theme": "operator-choice"},
        local=True,
    )

    workers = 4
    iterations = 5
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(workers)
    processes = [
        ctx.Process(
            target=_concurrent_compose_worker,
            args=(
                str(harness),
                str(knowledge),
                iterations,
                barrier,
            ),
        )
        for _ in range(workers)
    ]
    for process in processes:
        process.start()
    for process in processes:
        # 4 ``spawn``-context worker interpreters under real disk-lock
        # contention can take well over 120s to finish on a heavily loaded
        # shared machine (observed: >120s wall-clock under concurrent load
        # elsewhere on the host) -- generous headroom here avoids a false
        # failure from environmental contention rather than a genuine
        # atomicity regression; the assertions below are unchanged.
        process.join(timeout=300)
        assert process.exitcode == 0, f"compose worker exited {process.exitcode}"

    overlay = _read_overlay(harness)
    marker = overlay["_agentWorktreesKnowledgePluginOverlay"]
    assert overlay["theme"] == "operator-choice"
    assert overlay["extraKnownMarketplaces"] == marketplaces
    assert overlay["enabledPlugins"] == enabled
    assert marker["marketplaces"] == marketplaces
    assert marker["enabledPlugins"] == enabled
    output_dir = harness / ".github" / "copilot"
    assert list(output_dir.glob(".settings.local.json.*.tmp")) == []
