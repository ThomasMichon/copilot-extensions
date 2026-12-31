"""Code-owned, portable role templates; values are references, never credentials."""

from __future__ import annotations

from typing import Any


def _slot(name: str) -> dict[str, str]:
    return {"slot": name}


def actions_arc_template() -> dict[str, Any]:
    """ARC owns pods; supporting allocations must be explicitly selected."""
    references = (
        "scale_set", "forge_scope_ref", "runner_group_ref", "architecture",
        "artifact_ref", "configuration_ref", "credential_ref", "trust_policy_ref",
        "toolchain_ref", "cluster", "controller", "credential_service", "network",
    )
    numbers = (
        "min_runners", "max_runners", "cpu_millis", "memory_bytes", "disk_bytes",
        "limit_cpu_millis", "limit_memory_bytes", "limit_disk_bytes",
    )
    slot = _slot
    return {
        "schema": "fleet-manager.loadout-template", "version": 1,
        "id": "actions.arc", "revision": "1", "source": "fleet-manager",
        "slots": {
            **{name: {"type": "reference"} for name in references},
            **{name: {"type": "integer", "minimum": 0} for name in numbers},
        },
        "provides": ["actions.runner"],
        "requires": {capability: slot(name) for name, capability in (
            ("cluster", "kubernetes.cluster"), ("controller", "arc.controller"),
            ("credential_service", "forge.credential"), ("network", "runner.network"),
        )},
        "resources": {
            "units": slot("max_runners"),
            "reservation": {name: slot(name) for name in (
                "cpu_millis", "memory_bytes", "disk_bytes",
            )},
            "limit": {name: slot(f"limit_{name}") for name in (
                "cpu_millis", "memory_bytes", "disk_bytes",
            )},
        },
        "configuration": {
            "adapter": "helm.arc", "scale_set": slot("scale_set"),
            **{name: slot(name) for name in references if name != "scale_set"},
            "min_runners": slot("min_runners"), "max_runners": slot("max_runners"),
        },
    }


def _service_template(
    *,
    template_id: str,
    source: str,
    provides: list[str],
    domain: str,
    adapter: str = "container.service",
    require_gateway_route: bool = True,
) -> dict[str, Any]:
    """Portable container service template matching services/chat/container/loadout-catalog.json."""
    slot = _slot
    references: tuple[str, ...] = (
        "artifact_ref", "configuration_ref", "storage_ref", "credential_ref",
        "gateway_slot_ref", "manager_ref", "resource_ref", "container",
        *(("gateway",) if require_gateway_route else ()),
        "storage", "credentials", "manager", "network",
    )
    numbers = (
        "cpu_millis", "memory_bytes", "disk_bytes",
        "limit_cpu_millis", "limit_memory_bytes", "limit_disk_bytes",
    )
    requires: dict[str, dict[str, str]] = {
        "container.runtime": slot("container"),
    }
    if require_gateway_route:
        requires[f"gateway.{domain}-route"] = slot("gateway")
    requires.update({
        "storage.single-writer": slot("storage"),
        f"credential.{domain}-domain": slot("credentials"),
        "deployment.komodo": slot("manager"),
        "network.gateway-outbound": slot("network"),
    })
    return {
        "schema": "fleet-manager.loadout-template",
        "version": 1,
        "id": template_id,
        "revision": "1",
        "source": source,
        "slots": {
            **{name: {"type": "reference"} for name in references},
            **{name: {"type": "integer", "minimum": 1} for name in numbers},
        },
        "provides": list(provides),
        "requires": requires,
        "resources": {
            "units": 1,
            "reservation": {
                "cpu_millis": slot("cpu_millis"),
                "memory_bytes": slot("memory_bytes"),
                "disk_bytes": slot("disk_bytes"),
            },
            "limit": {
                "cpu_millis": slot("limit_cpu_millis"),
                "memory_bytes": slot("limit_memory_bytes"),
                "disk_bytes": slot("limit_disk_bytes"),
            },
        },
        "configuration": {
            "adapter": adapter,
            "artifact_ref": slot("artifact_ref"),
            "configuration_ref": slot("configuration_ref"),
            "storage_ref": slot("storage_ref"),
            "key_refs": [slot("credential_ref")],
            "gateway_slot_ref": slot("gateway_slot_ref"),
            "manager_ref": slot("manager_ref"),
            "resource_ref": slot("resource_ref"),
        },
    }


def gateway_service_template() -> dict[str, Any]:
    """Built-in template for services/gateway."""
    return _service_template(
        template_id="gateway.service",
        source="fleet-manager",
        provides=["gateway.ingress", "gateway.service"],
        domain="gateway",
        adapter="fleet-manager.gateway",
        require_gateway_route=False,
    )


def dispatch_service_template() -> dict[str, Any]:
    """Built-in template for services/dispatch."""
    return _service_template(
        template_id="dispatch.service",
        source="fleet-manager",
        provides=["queue.dispatch"],
        domain="dispatch",
    )


def pull_requests_service_template() -> dict[str, Any]:
    """Built-in template for services/pull-requests (and services/pr)."""
    return _service_template(
        template_id="pull-requests.service",
        source="fleet-manager",
        provides=["workflow.pull-requests"],
        domain="pull-requests",
    )


def index_service_template() -> dict[str, Any]:
    """Built-in template for services/index."""
    return _service_template(
        template_id="index.service",
        source="fleet-manager",
        provides=["search.index"],
        domain="index",
    )


def chat_service_template() -> dict[str, Any]:
    """Built-in template for services/chat."""
    return _service_template(
        template_id="chat.service",
        source="agent-chat-service",
        provides=["conversation.chat"],
        domain="chat",
    )


def ssh_service_template() -> dict[str, Any]:
    """Built-in template for services/ssh."""
    return _service_template(
        template_id="ssh.service",
        source="fleet-manager",
        provides=["transport.ssh"],
        domain="ssh",
    )


SERVICE_REF_TO_TEMPLATE_ID: dict[str, str] = {
    "services/gateway": "gateway.service",
    "services/dispatch": "dispatch.service",
    "services/pull-requests": "pull-requests.service",
    "services/pr": "pull-requests.service",
    "services/index": "index.service",
    "services/chat": "chat.service",
    "services/ssh": "ssh.service",
}

BUILTIN_SERVICE_TEMPLATE_IDS: frozenset[str] = frozenset(SERVICE_REF_TO_TEMPLATE_ID.values())


def builtin_service_templates() -> list[dict[str, Any]]:
    return [
        gateway_service_template(),
        dispatch_service_template(),
        pull_requests_service_template(),
        index_service_template(),
        chat_service_template(),
        ssh_service_template(),
    ]


def service_template_by_id(template_id: str) -> dict[str, Any] | None:
    for template in builtin_service_templates():
        if template["id"] == template_id:
            return template
    return None


def service_template_for_ref(service_ref: str) -> dict[str, Any] | None:
    template_id = SERVICE_REF_TO_TEMPLATE_ID.get(service_ref)
    if template_id is None:
        return None
    return service_template_by_id(template_id)


def builtin_templates() -> list[dict[str, Any]]:
    return [actions_arc_template(), *builtin_service_templates()]
