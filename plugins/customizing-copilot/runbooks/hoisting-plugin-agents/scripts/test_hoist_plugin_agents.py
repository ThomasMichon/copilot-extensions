"""Tests for hoist_plugin_agents.py -- the marketplace-agent delegation
workaround (hoisting-plugin-agents skill).

Stdlib + pytest only.
"""
from __future__ import annotations

import errno
import importlib.util
import json
import sys
from pathlib import Path, PurePosixPath

import pytest

_SCRIPT = Path(__file__).with_name("hoist_plugin_agents.py")
_spec = importlib.util.spec_from_file_location("hoist_plugin_agents", _SCRIPT)
assert _spec is not None and _spec.loader is not None
hoist = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = hoist
_spec.loader.exec_module(hoist)


def _settings(
    repo: Path, enabled: dict[str, bool], marketplaces: dict[str, object]
) -> None:
    path = repo / ".github" / "copilot" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"enabledPlugins": enabled, "extraKnownMarketplaces": marketplaces}
        ),
        encoding="utf-8",
    )


def _plugin_agent(
    repo: Path,
    marketplace_dir: str,
    plugin: str,
    agent_name: str,
    *,
    version: str = "0.1.0",
    body: str = "# An agent\n",
) -> Path:
    plugin_dir = repo / marketplace_dir / plugin
    (plugin_dir / "agents").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": plugin, "version": version}), encoding="utf-8"
    )
    agent_path = plugin_dir / "agents" / f"{agent_name}.agent.md"
    agent_path.write_text(
        f"---\nname: {agent_name}\ndescription: test\n---\n{body}",
        encoding="utf-8",
    )
    return agent_path


def _basic_repo(tmp_path: Path) -> Path:
    _settings(
        tmp_path,
        {"widget@mkt": True},
        {"mkt": {"source": {"source": "directory", "path": "./.ai"}}},
    )
    _plugin_agent(tmp_path, ".ai", "widget", "widget")
    return tmp_path


def test_enabled_plugin_agent_dirs_resolves_directory_marketplace(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    resolved = hoist.enabled_plugin_agent_dirs(repo)
    assert resolved == [("mkt", "widget", (repo / ".ai" / "widget" / "agents").resolve())]


def test_disabled_plugin_is_skipped(tmp_path: Path) -> None:
    _settings(
        tmp_path,
        {"widget@mkt": False},
        {"mkt": {"source": {"source": "directory", "path": "./.ai"}}},
    )
    _plugin_agent(tmp_path, ".ai", "widget", "widget")
    assert hoist.enabled_plugin_agent_dirs(tmp_path) == []


def test_non_directory_marketplace_is_skipped(tmp_path: Path) -> None:
    _settings(
        tmp_path,
        {"widget@mkt": True},
        {"mkt": {"source": {"source": "github", "repo": "example/example"}}},
    )
    assert hoist.enabled_plugin_agent_dirs(tmp_path) == []


def test_sync_writes_expected_output_with_rewritten_links(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    skill_ref = repo / ".ai" / "widget" / "skills" / "SKILL.md"
    skill_ref.parent.mkdir(parents=True)
    skill_ref.write_text("# skill\n", encoding="utf-8")
    agent_path = repo / ".ai" / "widget" / "agents" / "widget.agent.md"
    agent_path.write_text(
        "---\nname: widget\ndescription: test\n---\n"
        "See [the skill](../skills/SKILL.md) and "
        "[an anchor](#section) and "
        "[a URL](https://example.com/x).\n",
        encoding="utf-8",
    )

    written, stale = hoist.sync(repo, PurePosixPath(".github/agents"))
    assert stale == []
    output_path = repo / ".github" / "agents" / "widget.agent.md"
    assert output_path in written
    content = output_path.read_text(encoding="utf-8")
    assert "[the skill](../../.ai/widget/skills/SKILL.md)" in content
    assert "[an anchor](#section)" in content
    assert "[a URL](https://example.com/x)" in content
    assert "GENERATED" in content

    # Idempotent: second sync reports nothing new to write.
    written_again, stale_again = hoist.sync(repo, PurePosixPath(".github/agents"))
    assert written_again == []
    assert stale_again == []


def test_scan_reports_drift_without_writing(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    mismatches, stale = hoist.scan(repo, PurePosixPath(".github/agents"))
    assert len(mismatches) == 1
    assert stale == []
    assert not (repo / ".github" / "agents" / "widget.agent.md").exists()


def test_scan_reports_stale_output(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    hoist.sync(repo, PurePosixPath(".github/agents"))
    _settings(repo, {}, {})  # disable everything
    mismatches, stale = hoist.scan(repo, PurePosixPath(".github/agents"))
    assert mismatches == []
    assert stale == [repo.resolve() / ".github" / "agents" / "widget.agent.md"]


@pytest.mark.parametrize(
    "body",
    [
        "Body\n",
        f"Body mentions `{hoist._GENERATED_BANNER_MARKER}` in prose.\n",
        "Body before" + hoist._GENERATED_BANNER.format(source="example", version="1.0"),
        f"\n<!-- {hoist._GENERATED_BANNER_MARKER} from a hand-authored note -->\n",
    ],
    ids=["ordinary", "marker-in-prose", "banner-after-body", "similar-header"],
)
def test_hand_authored_output_is_never_stale_or_overwritten(
    tmp_path: Path, body: str
) -> None:
    repo = _basic_repo(tmp_path)
    output_dir = repo / hoist.DEFAULT_OUTPUT_DIR
    output_dir.mkdir(parents=True)
    hand_authored = output_dir / "reviewer.agent.md"
    original = (
        "---\nname: reviewer\ndescription: hand-authored, never hoisted\n---\n" + body
    ).encode("utf-8")
    hand_authored.write_bytes(original)

    mismatches, stale = hoist.scan(repo, hoist.DEFAULT_OUTPUT_DIR)
    assert mismatches == [output_dir / "widget.agent.md"]
    assert stale == []
    written, stale = hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)
    assert written == [output_dir / "widget.agent.md"]
    assert stale == []
    assert hand_authored.read_bytes() == original

    _plugin_agent(repo, ".ai", "widget", "reviewer")
    for operation in (hoist.scan, hoist.sync):
        with pytest.raises(hoist.HoistError, match=r"destination conflict:.*reviewer\.agent\.md"):
            operation(repo, hoist.DEFAULT_OUTPUT_DIR)
        assert hand_authored.read_bytes() == original


def test_sync_checks_all_destinations_before_changing_outputs(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    marketplaces: dict[str, object] = {
        "mkt": {"source": {"source": "directory", "path": "./.ai"}}
    }
    _settings(repo, {"widget@mkt": True, "old@mkt": True}, marketplaces)
    _plugin_agent(repo, ".ai", "old", "old")
    hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)
    _settings(repo, {"widget@mkt": True}, marketplaces)
    _plugin_agent(repo, ".ai", "widget", "first")
    _plugin_agent(repo, ".ai", "widget", "last")
    output_dir = repo / hoist.DEFAULT_OUTPUT_DIR
    original = b"---\nname: custom\n---\nHand-authored agent\n"
    collision = output_dir / "widget.agent.md"
    collision.write_bytes(original)
    (output_dir / "last.agent.md").write_bytes(original)
    before = {path.name: path.read_bytes() for path in output_dir.iterdir()}

    with pytest.raises(hoist.HoistError, match="destination conflict:") as error:
        hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)

    assert collision.name in str(error.value)
    assert "last.agent.md" in str(error.value)
    assert {path.name: path.read_bytes() for path in output_dir.iterdir()} == before


@pytest.mark.parametrize("operation", ["scan", "sync"])
def test_cli_exits_2_for_destination_conflict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    repo = _basic_repo(tmp_path)
    collision = repo / hoist.DEFAULT_OUTPUT_DIR / "widget.agent.md"
    collision.parent.mkdir(parents=True)
    original = b"---\nname: widget\n---\nHand-authored agent\n"
    collision.write_bytes(original)

    assert hoist.main([operation, str(repo)]) == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "destination conflict:" in captured.err
    assert str(collision) in captured.err
    assert collision.read_bytes() == original


@pytest.mark.parametrize("kind", ["binary", "directory", "missing-frontmatter"])
def test_refuses_foreign_destination(tmp_path: Path, kind: str) -> None:
    repo = _basic_repo(tmp_path)
    collision = repo / hoist.DEFAULT_OUTPUT_DIR / "widget.agent.md"
    collision.parent.mkdir(parents=True)
    original = b"\xff\xfe" if kind == "binary" else hoist._GENERATED_BANNER.format(
        source="example", version="1.0"
    ).encode("utf-8")
    if kind == "directory":
        collision.mkdir()
    else:
        collision.write_bytes(original)

    for operation in (hoist.scan, hoist.sync):
        with pytest.raises(hoist.HoistError, match=r"destination conflict:.*widget\.agent\.md"):
            operation(repo, hoist.DEFAULT_OUTPUT_DIR)
        if kind == "directory":
            assert collision.is_dir()
            assert not list(collision.iterdir())
        else:
            assert collision.read_bytes() == original


@pytest.mark.parametrize("read_method", ["read_text", "read_bytes"])
def test_refuses_unreadable_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_method: str
) -> None:
    repo = _basic_repo(tmp_path)
    ([output], _) = hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)
    original = output.read_bytes()
    _plugin_agent(repo, ".ai", "widget", "first")
    read = getattr(Path, read_method)

    def refuse(path: Path, *args: object, **kwargs: object) -> object:
        if path == output:
            raise PermissionError("test read failure")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, read_method, refuse)
        for operation in (hoist.scan, hoist.sync):
            with pytest.raises(hoist.HoistError, match=r"destination conflict:.*widget\.agent\.md"):
                operation(repo, hoist.DEFAULT_OUTPUT_DIR)
    assert output.read_bytes() == original
    assert not output.with_name("first.agent.md").exists()


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except NotImplementedError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno in (
            errno.EACCES, errno.EPERM, errno.ENOTSUP
        ):
            pytest.skip(f"symlink creation unavailable: {exc}")
        raise


@pytest.mark.parametrize("dangling", [False, True])
def test_symlinks_are_never_overwritten_or_removed(tmp_path: Path, dangling: bool) -> None:
    repo = _basic_repo(tmp_path)
    ([collision], _) = hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)
    copied = collision.read_bytes()
    target = repo / "target.agent.md"
    if not dangling:
        target.write_bytes(copied)
    collision.unlink()
    _symlink(collision, target)
    link_target = collision.readlink()
    sibling = collision.with_name("other.agent.md")
    _symlink(sibling, target)

    for operation in (hoist.scan, hoist.sync):
        with pytest.raises(hoist.HoistError, match=r"destination conflict:.*widget\.agent\.md"):
            operation(repo, hoist.DEFAULT_OUTPUT_DIR)
    _settings(repo, {}, {})
    assert hoist.scan(repo, hoist.DEFAULT_OUTPUT_DIR) == ([], [])
    assert hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR) == ([], [])
    assert collision.readlink() == sibling.readlink() == link_target
    if dangling:
        assert not target.exists()
    else:
        assert target.read_bytes() == copied


def test_sync_refreshes_hoisted_output_with_crlf(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    ([output], _) = hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR)
    output.write_bytes(output.read_bytes().replace(b"\n", b"\r\n"))
    _plugin_agent(repo, ".ai", "widget", "widget", version="2.0.0", body="Updated agent\n")

    assert hoist.scan(repo, hoist.DEFAULT_OUTPUT_DIR) == ([output], [])
    assert hoist.sync(repo, hoist.DEFAULT_OUTPUT_DIR) == ([output], [])
    assert output.read_bytes().endswith(b"Updated agent\n")
    assert b"(plugin version 2.0.0)" in output.read_bytes()
    assert hoist.scan(repo, hoist.DEFAULT_OUTPUT_DIR) == ([], [])


@pytest.mark.parametrize("kind", ["parent", "absolute", "symlink"])
def test_output_directory_must_stay_inside_repo(tmp_path: Path, kind: str) -> None:
    repo = _basic_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "parent":
        output_dir = PurePosixPath("../outside")
    elif kind == "absolute":
        output_dir = PurePosixPath((repo / "absolute").as_posix())
    else:
        _symlink(repo / "link", outside, directory=True)
        output_dir = PurePosixPath("link")

    for operation in (hoist.scan, hoist.sync):
        with pytest.raises(hoist.HoistError, match="output directory"):
            operation(repo, output_dir)
    assert not list(outside.iterdir())
    assert not (repo / "absolute").exists()


def test_a_previously_hoisted_file_is_still_treated_as_stale_when_disabled(tmp_path: Path) -> None:
    # The provenance check must not weaken the existing, intended behavior:
    # a file this script actually wrote is still cleaned up once its plugin
    # is disabled.
    repo = _basic_repo(tmp_path)
    hoist.sync(repo, PurePosixPath(".github/agents"))
    _settings(repo, {}, {})  # disable everything

    written, stale = hoist.sync(repo, PurePosixPath(".github/agents"))

    assert written == []
    assert stale == [repo.resolve() / ".github" / "agents" / "widget.agent.md"]
    assert not (repo / ".github" / "agents" / "widget.agent.md").exists()


def test_conflicting_agent_names_across_plugins_raise(tmp_path: Path) -> None:
    _settings(
        tmp_path,
        {"widget@mkt": True, "gadget@mkt": True},
        {"mkt": {"source": {"source": "directory", "path": "./.ai"}}},
    )
    _plugin_agent(tmp_path, ".ai", "widget", "shared-name")
    _plugin_agent(tmp_path, ".ai", "gadget", "shared-name")
    with pytest.raises(hoist.HoistError):
        hoist.desired(tmp_path, PurePosixPath(".github/agents"))


def test_missing_settings_file_raises(tmp_path: Path) -> None:
    with pytest.raises(hoist.HoistError):
        hoist.enabled_plugin_agent_dirs(tmp_path)


def test_relative_link_escaping_repo_root_raises(tmp_path: Path) -> None:
    repo = _basic_repo(tmp_path)
    agent_path = repo / ".ai" / "widget" / "agents" / "widget.agent.md"
    agent_path.write_text(
        "---\nname: widget\ndescription: test\n---\n"
        "[escape](../../../../outside.md)\n",
        encoding="utf-8",
    )
    with pytest.raises(hoist.HoistError):
        hoist.desired(repo, PurePosixPath(".github/agents"))


def test_marketplace_path_escape_raises(tmp_path: Path) -> None:
    _settings(
        tmp_path,
        {"widget@mkt": True},
        {"mkt": {"source": {"source": "directory", "path": "../outside"}}},
    )
    with pytest.raises(hoist.HoistError):
        hoist.enabled_plugin_agent_dirs(tmp_path)
