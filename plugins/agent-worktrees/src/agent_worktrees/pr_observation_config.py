"""Repository-owned observation policy; configuration never waives native gates."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

_VALID_POLICY_RULE_KINDS = frozenset({
    "agent",
    "human",
    "composite",
    "blocking",
    "informational",
    "advisory",
})
_KNOWN_REQUIREMENT_BOOL_KEYS = (
    "non_author",
    "approval_after_push",
    "required_reviewers",
    "resolved_comments",
    "no_blocking_votes",
)
_KNOWN_REQUIREMENT_KEYS = frozenset({"minimum_approvals", *_KNOWN_REQUIREMENT_BOOL_KEYS})


@dataclass(frozen=True)
class PolicyRule:
    name: str = ""
    policy_id: str = ""
    context_name: str = ""
    context_genre: str = ""
    policy_type: str = ""
    label: str = ""
    kind: str = "agent"

    def matches(self, policy: dict[str, Any]) -> bool:
        selectors = (
            (self.name, policy.get("name")),
            (self.policy_id, str(policy.get("id", ""))),
            (self.context_name, policy.get("context_name")),
            (self.context_genre, policy.get("context_genre")),
            (self.policy_type, policy.get("policy_type")),
        )
        return all(not expected or expected.casefold() == str(actual or "").casefold()
                   for expected, actual in selectors)


@dataclass(frozen=True)
class PolicyExtensionConfig:
    name: str = ""
    command: tuple[str, ...] = ()
    timeout_s: float | None = None
    required: bool = False
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ObservationConfig:
    enabled: bool = True
    reviews: bool = True
    comments: bool = True
    policies: bool = True
    builds: bool = True
    minimum_approvals: int = 1
    non_author: bool = True
    approval_after_push: bool = True
    required_reviewers: bool = True
    resolved_comments: bool = True
    no_blocking_votes: bool = True
    extra_requirements: tuple[tuple[str, Any], ...] = ()
    policy_rules: tuple[PolicyRule, ...] = ()
    policy_extensions: tuple[PolicyExtensionConfig, ...] = ()
    guidance: str = ""


def _mapping(value: object, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"{label} has unknown keys: {', '.join(sorted(map(str, unknown)))}")
    return value


def _boolean(data: dict[str, Any], key: str, default: bool, label: str) -> bool:
    value = data.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return value


def _parse_policy_extensions(raw: object) -> tuple[PolicyExtensionConfig, ...]:
    if not isinstance(raw, list) or len(raw) > 100:
        raise ValueError("pr.observation.policy_extensions must be a list of at most 100 entries")
    parsed: list[PolicyExtensionConfig] = []
    for raw_ext in raw:
        ext = _mapping(
            raw_ext,
            {"name", "command", "timeout_s", "required", "env"},
            "pr.observation.policy_extensions[]",
        )
        name = ext.get("name", "")
        if not isinstance(name, str) or len(name) > 256:
            raise ValueError("pr.observation.policy_extensions[].name must be a bounded string")
        raw_cmd = ext.get("command")
        if (
            not isinstance(raw_cmd, list)
            or not raw_cmd
            or len(raw_cmd) > 64
            or any(not isinstance(part, str) or not part.strip() or len(part) > 1024 for part in raw_cmd)
        ):
            raise ValueError(
                "pr.observation.policy_extensions[].command must be a non-empty list of bounded strings"
            )
        raw_timeout = ext.get("timeout_s")
        timeout_s: float | None = None
        if raw_timeout is not None:
            if (
                type(raw_timeout) not in (int, float)
                or not math.isfinite(float(raw_timeout))
                or float(raw_timeout) <= 0
            ):
                raise ValueError(
                    "pr.observation.policy_extensions[].timeout_s must be a positive finite number"
                )
            timeout_s = float(raw_timeout)
        required = _boolean(ext, "required", False, "pr.observation.policy_extensions[]")
        raw_env = ext.get("env")
        env_pairs: list[tuple[str, str]] = []
        if raw_env is not None:
            if not isinstance(raw_env, dict) or len(raw_env) > 64:
                raise ValueError("pr.observation.policy_extensions[].env must be a bounded mapping")
            for key, val in sorted(raw_env.items()):
                if (
                    not isinstance(key, str) or not key.strip() or len(key) > 128
                    or not isinstance(val, str) or len(val) > 1024
                ):
                    raise ValueError("pr.observation.policy_extensions[].env keys and values must be bounded strings")
                env_pairs.append((key.strip(), val))
        parsed.append(PolicyExtensionConfig(
            name=name.strip(),
            command=tuple(part.strip() for part in raw_cmd),
            timeout_s=timeout_s,
            required=required,
            env=tuple(env_pairs),
        ))
    return tuple(parsed)


def parse_observation(raw: object) -> ObservationConfig | None:
    if raw is None:
        return None
    data = _mapping(
        raw,
        {"enabled", "features", "requirements", "policy_rules", "policy_extensions", "guidance"},
        "pr.observation",
    )
    features = _mapping(data.get("features", {}), {"reviews", "comments", "policies", "builds"},
                        "pr.observation.features")
    raw_requirements = data.get("requirements", {})
    if not isinstance(raw_requirements, dict):
        raise ValueError("pr.observation.requirements must be a mapping")
    count = raw_requirements.get("minimum_approvals", 1)
    if type(count) is not int or not 0 <= count <= 100:
        raise ValueError("pr.observation.requirements.minimum_approvals must be an integer from 0 to 100")
    extra_requirements: list[tuple[str, Any]] = []
    for key, val in sorted(raw_requirements.items()):
        if key in _KNOWN_REQUIREMENT_KEYS:
            continue
        if not isinstance(key, str) or not key.strip() or len(key) > 128:
            raise ValueError("pr.observation.requirements keys must be bounded non-empty strings")
        if type(val) is bool or type(val) is int:
            extra_requirements.append((key.strip(), val))
        elif type(val) is float and math.isfinite(val):
            extra_requirements.append((key.strip(), val))
        elif isinstance(val, str) and len(val) <= 1024:
            extra_requirements.append((key.strip(), val))
        else:
            raise ValueError(
                f"pr.observation.requirements.{key} must be a boolean, finite number, or bounded string"
            )
    rules = data.get("policy_rules", [])
    if not isinstance(rules, list) or len(rules) > 100:
        raise ValueError("pr.observation.policy_rules must be a list of at most 100 rules")
    parsed = []
    for raw_rule in rules:
        rule = _mapping(
            raw_rule,
            {"name", "policy_id", "context_name", "context_genre", "policy_type", "label", "kind"},
            "pr.observation.policy_rules[]",
        )
        values = {}
        for key in ("name", "policy_id", "context_name", "context_genre", "policy_type"):
            value = rule.get(key, "")
            if not isinstance(value, str) or len(value) > 256:
                raise ValueError(f"pr.observation.policy_rules[].{key} must be a bounded string")
            values[key] = value.strip()
        if not any(values.values()):
            raise ValueError("pr.observation.policy_rules[] needs a policy/context selector")
        label = rule.get("label", "")
        if not isinstance(label, str) or len(label) > 256:
            raise ValueError("pr.observation.policy_rules[].label must be a bounded string")
        kind = rule.get("kind", "agent")
        if not isinstance(kind, str) or kind not in _VALID_POLICY_RULE_KINDS:
            raise ValueError(
                "pr.observation.policy_rules[].kind must be one of "
                "agent, human, composite, blocking, informational, or advisory"
            )
        parsed.append(PolicyRule(**values, label=label.strip(), kind=kind))
    extensions = _parse_policy_extensions(data.get("policy_extensions", []))
    guidance = data.get("guidance", "")
    if not isinstance(guidance, str) or len(guidance) > 16_384:
        raise ValueError("pr.observation.guidance must be a string of at most 16384 characters")
    return ObservationConfig(
        enabled=_boolean(data, "enabled", True, "pr.observation"),
        **{key: _boolean(features, key, True, "pr.observation.features")
           for key in ("reviews", "comments", "policies", "builds")},
        minimum_approvals=count,
        **{key: _boolean(raw_requirements, key, True, "pr.observation.requirements")
           for key in _KNOWN_REQUIREMENT_BOOL_KEYS},
        extra_requirements=tuple(extra_requirements),
        policy_rules=tuple(parsed),
        policy_extensions=extensions,
        guidance=guidance.strip(),
    )
