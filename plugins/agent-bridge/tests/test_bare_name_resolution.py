"""Bare-name resolution across namespaces + collision balk (#50)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from agent_bridge.agent_registry import (
    AgentConfig,
    AgentResolver,
    AmbiguousAgentError,
    CliNamespaceResolver,
    NamespaceAgentInfo,
    NamespaceResolver,
)
from agent_bridge.session_targeting_cli import _match_agents
from agent_bridge.transport import PluginRef, SpawnTarget


class _NsResolver(CliNamespaceResolver):
    """Configurable mock namespace resolver."""

    def __init__(self, prefix: str, infos: list[NamespaceAgentInfo]) -> None:
        super().__init__(prefix, "synthetic-provider")
        self._infos = infos
        self.resolved: list[str] = []

    @property
    def prefix(self) -> str:
        return self._prefix

    async def resolve(
        self,
        name: str,
        *,
        extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        self.resolved.append(name)
        return SpawnTarget(
            type="command", spawn_command=["echo", f"{self._prefix}:{name}"]
        )

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        return list(self._infos)

    async def ensure_ready(self, name: str) -> None:
        pass

    async def target_repo(self, name: str) -> None:
        return None


def test_namespace_agent_info_aliases_default() -> None:
    assert NamespaceAgentInfo(name="x").aliases == []


@pytest.mark.asyncio
async def test_bare_friendly_name_resolves_to_raw(permitted_provider_hosting: Any) -> None:
    r = AgentResolver({}, {})
    cs = _NsResolver("codespace", [
        NamespaceAgentInfo(name="type-filters-adoption-7qv",
                           aliases=["type-filters-adoption"]),
    ])
    r.register_namespace_resolver(cs)
    target = await r.resolve_async("type-filters-adoption")  # friendly, no prefix
    # Spawns against the RAW name.
    assert target.spawn_command == ["echo", "codespace:type-filters-adoption-7qv"]
    # Readiness and both staging checks retain the canonical name.
    assert cs.resolved == ["type-filters-adoption-7qv"] * 3


@pytest.mark.asyncio
async def test_bare_name_collision_across_namespaces_balks() -> None:
    r = AgentResolver({}, {})
    r.register_namespace_resolver(
        _NsResolver("codespace", [NamespaceAgentInfo(name="foo-aaa", aliases=["foo"])])
    )
    r.register_namespace_resolver(
        _NsResolver("container", [NamespaceAgentInfo(name="foo")])
    )
    with pytest.raises(AmbiguousAgentError) as ei:
        await r.resolve_async("foo")
    msg = str(ei.value)
    assert "codespace:foo-aaa" in msg
    assert "container:foo" in msg
    assert len(ei.value.candidates) == 2


@pytest.mark.asyncio
async def test_bare_name_collision_static_vs_namespace_balks() -> None:
    r = AgentResolver({"foo": AgentConfig(name="foo", project="p")}, {})
    r.register_namespace_resolver(
        _NsResolver("codespace", [NamespaceAgentInfo(name="foo-aaa", aliases=["foo"])])
    )
    with pytest.raises(AmbiguousAgentError) as ei:
        await r.resolve_async("foo")
    assert "foo" in ei.value.candidates  # bare static label
    assert "codespace:foo-aaa" in str(ei.value)


@pytest.mark.asyncio
async def test_explicit_prefix_bypasses_collision(permitted_provider_hosting: Any) -> None:
    r = AgentResolver({}, {})
    r.register_namespace_resolver(
        _NsResolver("codespace", [NamespaceAgentInfo(name="foo-aaa", aliases=["foo"])])
    )
    r.register_namespace_resolver(
        _NsResolver("container", [NamespaceAgentInfo(name="foo")])
    )
    # `codespace:` constrains resolution -- no ambiguity even though `foo`
    # collides across namespaces.
    target = await r.resolve_async("codespace:foo-aaa")
    assert target.spawn_command == ["echo", "codespace:foo-aaa"]


@pytest.mark.asyncio
async def test_bare_static_agent_still_resolves() -> None:
    r = AgentResolver({"local-agent": AgentConfig(name="local-agent", project="p")}, {})
    r.register_namespace_resolver(
        _NsResolver("codespace", [NamespaceAgentInfo(name="other-xxx", aliases=["other"])])
    )
    target = await r.resolve_async("local-agent")
    assert target.type == "local"


@pytest.mark.asyncio
async def test_failing_resolver_does_not_break_resolution(permitted_provider_hosting: Any) -> None:
    class _Boom(_NsResolver):
        async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
            raise RuntimeError("gh down")

    r = AgentResolver({}, {})
    r.register_namespace_resolver(_Boom("codespace", []))
    r.register_namespace_resolver(
        _NsResolver("container", [NamespaceAgentInfo(name="foo")])
    )
    # The codespace resolver's list() blows up but resolution still finds foo.
    target = await r.resolve_async("foo")
    assert target.spawn_command == ["echo", "container:foo"]


# -- Modifier namespaces (admin:) must not pollute bare-name resolution -------

from agent_bridge.admin_resolver import AdminResolver  # noqa: E402


class _ModifierNsResolver(_NsResolver):
    """A namespace resolver that opts out of bare-name resolution."""

    @property
    def bare_addressable(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_non_bare_addressable_resolver_excluded_from_candidates() -> None:
    # A modifier resolver mirrors the static agent's base name, but because it
    # is not bare-addressable it must not collide -- bare resolves to static.
    r = AgentResolver({"foo": AgentConfig(name="foo", project="p")}, {})
    r.register_namespace_resolver(
        _ModifierNsResolver("admin", [NamespaceAgentInfo(name="foo")])
    )
    target = await r.resolve_async("foo")
    assert target.type == "local"


@pytest.mark.asyncio
async def test_admin_resolver_does_not_shadow_bare_static_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The admin: twin must not make the bare name ambiguous. A requires_admin
    # agent's bare name auto-relays to the elevated sub-daemon (Cap 2 Slice 3)
    # when relay is applicable -- here we force it applicable so the assertion
    # is platform-independent.
    from agent_bridge import elevated

    monkeypatch.setattr(elevated, "relay_applicable", lambda req: bool(req))
    monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
    # Pin the dynamically-discovered sub-daemon port (post-#694 it is an
    # OS-assigned ephemeral port; asserting a fixed 9281 was stale, #839).
    monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

    r = AgentResolver(
        {"spo": AgentConfig(name="spo", project="p", requires_admin=True, cwd=str(tmp_path))}, {}
    )
    r.register_namespace_resolver(cast(NamespaceResolver, AdminResolver(r)))
    target = await r.resolve_async("spo")
    assert target.type == "command"
    assert target.project == "p"
    assert target.spawn_command is not None
    assert target.spawn_command[-2:] == ["ws://127.0.0.1:59051/acp/spo", "--stdio"]
    assert "subtok" not in target.spawn_command


@pytest.mark.asyncio
async def test_bare_requires_admin_stays_local_when_relay_not_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    # Off Windows / already elevated, relay is not applicable, so a bare
    # requires_admin agent falls through to normal (local) resolution.
    from agent_bridge import elevated

    monkeypatch.setattr(elevated, "relay_applicable", lambda req: False)
    r = AgentResolver(
        {"spo": AgentConfig(name="spo", project="p", requires_admin=True)}, {}
    )
    r.register_namespace_resolver(cast(NamespaceResolver, AdminResolver(r)))
    target = await r.resolve_async("spo")
    assert target.type == "local"
    assert target.project == "p"


@pytest.mark.asyncio
async def test_admin_list_is_opt_in_only() -> None:
    # Only agents flagged requires_admin get an admin: twin; the rest don't.
    r = AgentResolver(
        {
            "spo": AgentConfig(name="spo", project="p", requires_admin=True),
            "dotfiles": AgentConfig(name="dotfiles", project="p"),
        },
        {},
    )
    admin = AdminResolver(r)
    names = {info.name for info in await admin.list()}
    assert names == {"spo"}


@pytest.mark.asyncio
async def test_admin_prefix_rejects_non_opted_in_agent() -> None:
    # admin:<name> on an agent that didn't opt in fails with clear guidance.
    r = AgentResolver(
        {"dotfiles": AgentConfig(name="dotfiles", spawn_command=["copilot"])}, {}
    )
    r.register_namespace_resolver(cast(NamespaceResolver, AdminResolver(r)))
    with pytest.raises(RuntimeError, match="requires_admin"):
        await r.resolve_async("admin:dotfiles")


@pytest.mark.asyncio
async def test_admin_prefix_still_elevates_explicitly(monkeypatch: pytest.MonkeyPatch, permitted_provider_hosting: Any) -> None:
    # admin: stays opt-in -- the explicit prefix resolves an opted-in agent and
    # routes it through the elevated sub-daemon relay (no gsudo / RunAs, no
    # CLI-side difference from a bare elevated agent).
    from agent_bridge import elevated

    monkeypatch.setattr(elevated, "relay_applicable", lambda req: True)
    monkeypatch.setattr(elevated, "ensure_running", lambda: "subtok")
    # Pin the dynamically-discovered sub-daemon port (#839).
    monkeypatch.setattr(elevated, "discovered_port", lambda *a, **k: 59051)

    r = AgentResolver(
        {
            "spo": AgentConfig(
                name="spo", spawn_command=["copilot"], requires_admin=True
            )
        },
        {},
    )
    r.register_namespace_resolver(cast(NamespaceResolver, AdminResolver(r)))
    target = await r.resolve_async("admin:spo")
    assert target.type == "command"
    assert target.spawn_command is not None
    assert target.spawn_command[-2:] == ["ws://127.0.0.1:59051/acp/spo", "--stdio"]
    assert "subtok" not in target.spawn_command


def test_admin_resolver_is_not_bare_addressable() -> None:
    assert AdminResolver(AgentResolver({}, {})).bare_addressable is False


def _agent(name: str, aliases: list[str] | None = None) -> dict[str, Any]:
    return {"name": name, "aliases": aliases or []}


def test_match_prefixed_friendly_alias_to_canonical() -> None:
    agents = [_agent("codespace:type-filters-adoption-7qv",
                     aliases=["codespace:type-filters-adoption"])]
    # Prefixed friendly name resolves to the raw canonical name.
    assert _match_agents("codespace:type-filters-adoption", agents) == [
        "codespace:type-filters-adoption-7qv"
    ]


def test_match_bare_friendly_via_alias_bare_form() -> None:
    agents = [_agent("codespace:type-filters-adoption-7qv",
                     aliases=["codespace:type-filters-adoption"])]
    assert _match_agents("type-filters-adoption", agents) == [
        "codespace:type-filters-adoption-7qv"
    ]


def test_match_exact_raw_name() -> None:
    agents = [_agent("codespace:foo-aaa", aliases=["codespace:foo"])]
    assert _match_agents("codespace:foo-aaa", agents) == ["codespace:foo-aaa"]


def test_match_bare_collision_returns_all() -> None:
    agents = [
        _agent("codespace:foo-aaa", aliases=["codespace:foo"]),
        _agent("container:foo"),
    ]
    matches = _match_agents("foo", agents)
    assert set(matches) == {"codespace:foo-aaa", "container:foo"}


def test_match_none() -> None:
    agents = [_agent("codespace:foo-aaa", aliases=["codespace:foo"])]
    assert _match_agents("nope", agents) == []


def test_match_bare_skips_non_bare_addressable_modifier() -> None:
    # admin: mirrors the static agent under the same base name but is flagged
    # not bare-addressable -- a bare name must resolve to the static agent only.
    agents: list[dict[str, Any]] = [
        {"name": "dotfiles", "aliases": []},
        {"name": "admin:dotfiles", "aliases": [], "bare_addressable": False},
    ]
    assert _match_agents("dotfiles", agents) == ["dotfiles"]


def test_match_explicit_admin_prefix_still_matches() -> None:
    agents: list[dict[str, Any]] = [
        {"name": "dotfiles", "aliases": []},
        {"name": "admin:dotfiles", "aliases": [], "bare_addressable": False},
    ]
    # The explicit prefix is an exact-name match -- not gated by the flag.
    assert _match_agents("admin:dotfiles", agents) == ["admin:dotfiles"]
