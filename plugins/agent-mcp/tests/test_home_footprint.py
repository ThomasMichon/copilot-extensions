"""MCP consumers use the selected ordinary data home, not its install-code override."""

from pathlib import Path

import pytest

from agent_mcp import sockio
from agent_mcp.home import default_home_dir
from agent_mcp.materialize import default_dest


@pytest.mark.parametrize("selection", ("legacy", "new"))
@pytest.mark.parametrize("relative_profile", (False, True), ids=("absolute-home", "relative-home"))
def test_selector_routes_mcp_socket_and_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str, relative_profile: bool,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("home") if relative_profile else home))
    monkeypatch.delenv("AGENT_MCP_HOME", raising=False)
    monkeypatch.delenv("AGENT_MCP_SERVE_SOCKET", raising=False)
    monkeypatch.setenv("AGENT_MCP_INSTALL_DIR", str(tmp_path / "separate-code-install"))
    selected = home / ".agent-mcp" if selection == "legacy" else suite / "apps" / "agent-mcp"

    assert default_home_dir() == selected
    assert sockio.default_socket_path() == selected / "current" / "serve.sock"
    assert default_dest() == selected / "materialized"
    assert not selected.exists()

    override = tmp_path / "explicit-data"
    monkeypatch.setenv("AGENT_MCP_HOME", str(override))
    assert sockio.default_socket_path() == override / "current" / "serve.sock"
    assert default_dest() == override / "materialized"
