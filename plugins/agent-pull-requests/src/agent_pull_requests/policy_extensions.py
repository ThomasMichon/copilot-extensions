"""Pluggable repository PR policy rules and external policy-extension seam.

Keeps core forge drivers (GitHub, Gitea, Azure DevOps) generic while allowing
repositories and downstream harness plugins to declare:

1. **Declarative ``pr.observation.policy_rules``** classifying native status
   and branch-policy contexts as ``human``, ``composite``, ``informational``,
   ``advisory``, or ``blocking``.
2. **Executable ``pr.observation.policy_extensions``** (from trusted control-
   plane, plugin, or machine-local configuration) that receive a secret-free
   normalized JSON snapshot of PR status/checks/reviewers on stdin and emit
   structured JSON ``classifications``, ``gates``, ``barriers``, and ``warnings``.

Security & fail-closed guarantees:
- Untrusted in-repo committed configuration cannot execute arbitrary commands
  unless explicitly opted in via ``AGENT_PULL_REQUESTS_ALLOW_INREPO_POLICY_EXTENSIONS=1``.
- Sensitive credential environment variables are stripped before spawning an
  extension subprocess.
- Missing, timed-out, or malformed extension output is recorded in
  ``extension_errors`` and prevents ``only_human_gates_remaining`` from
  reporting True.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agent_procutil import no_window_kwargs

PolicyKind = Literal["human", "composite", "informational", "advisory", "blocking"]

VALID_POLICY_KINDS: frozenset[str] = frozenset({
    "human",
    "composite",
    "informational",
    "advisory",
    "blocking",
})
ALLOW_INREPO_EXTENSIONS_ENV = "AGENT_PULL_REQUESTS_ALLOW_INREPO_POLICY_EXTENSIONS"
DEFAULT_EXTENSION_TIMEOUT_S = 10.0
MIN_EXTENSION_TIMEOUT_S = 0.5
MAX_EXTENSION_TIMEOUT_S = 60.0
MAX_EXTENSION_OUTPUT_BYTES = 524_288
EXTENSION_PROTOCOL_SCHEMA = "agent-pull-requests.policy-extension/v1"

_SATISFIED_STATES: frozenset[str] = frozenset({"approved", "succeeded", "success", "notapplicable", "skipped"})
_SECRET_ENV_PREFIXES: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITEA_TOKEN",
    "AZURE_DEVOPS_EXT_PAT",
    "SYSTEM_ACCESSTOKEN",
    "AGENT_VAULT_PASSWORD",
    "AGENT_VAULT_TOKEN",
)
_TRUSTED_CONFIG_SOURCES: frozenset[str] = frozenset({
    "machine-local",
    "project",
    "related",
    "global",
    "control-plane",
    "plugin",
})


@dataclass(frozen=True)
class PolicyRule:
    """Declarative classifier for one PR status or branch-policy context."""

    kind: PolicyKind
    name: str = ""
    context_name: str = ""
    context_genre: str = ""
    policy_type: str = ""
    label: str = ""

    def matches(self, check: Mapping[str, Any]) -> bool:
        """Return True iff ``check`` matches all non-empty selectors on this rule."""
        if not any((self.name, self.context_name, self.context_genre, self.policy_type)):
            return False
        chk_name = str(check.get("name") or "").strip().casefold()
        chk_settings = str(check.get("settings_name") or "").strip().casefold()
        chk_ctx_name = str(check.get("context_name") or "").strip().casefold()
        chk_ctx_genre = str(check.get("context_genre") or "").strip().casefold()
        chk_ptype = str(check.get("policy_type") or "").strip().casefold()

        if self.name:
            target = self.name.strip().casefold()
            name_candidates = {c for c in (chk_name, chk_settings, chk_ctx_name) if c}
            if target not in name_candidates and not any(
                c.endswith(f": {target}") or c.endswith(f"/{target}") for c in name_candidates
            ):
                return False
        if self.context_name:
            target_cn = self.context_name.strip().casefold()
            cn_candidates = {c for c in (chk_ctx_name, chk_name, chk_settings) if c}
            if target_cn not in cn_candidates and not any(
                c.endswith(f"/{target_cn}") or c.endswith(f": {target_cn}") for c in cn_candidates
            ):
                return False
        if self.context_genre:
            target_cg = self.context_genre.strip().casefold()
            if chk_ctx_genre != target_cg and not chk_name.startswith(f"{target_cg}/"):
                return False
        if self.policy_type:
            target_pt = self.policy_type.strip().casefold()
            if chk_ptype != target_pt:
                return False
        return True


@dataclass(frozen=True)
class PolicyExtensionSpec:
    """Configured external policy-extension command (secret-free JSON stdin/stdout)."""

    name: str
    command: tuple[str, ...]
    timeout_s: float = DEFAULT_EXTENSION_TIMEOUT_S
    required: bool = False
    trusted: bool = True


@dataclass(frozen=True)
class PolicyObservationConfig:
    """Immutable parsed PR observation policy rules, extensions, and requirements."""

    rules: tuple[PolicyRule, ...] = ()
    extensions: tuple[PolicyExtensionSpec, ...] = ()
    requirements: tuple[tuple[str, Any], ...] = ()

    def requirements_dict(self) -> dict[str, Any]:
        return dict(self.requirements)


def _is_trusted_source(source: str) -> bool:
    norm = source.strip().lower()
    if norm in _TRUSTED_CONFIG_SOURCES:
        return True
    if norm.startswith(("machine", "project", "related", "global", "plugin")):
        return True
    return False


def _allow_inrepo_extensions() -> bool:
    raw = os.environ.get(ALLOW_INREPO_EXTENSIONS_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def extract_policy_observation_config(
    merged_pr: Mapping[str, Any],
    *,
    source: str = "",
) -> PolicyObservationConfig | None:
    """Parse ``pr.observation.{policy_rules,policy_extensions,requirements}`` into an immutable config."""
    raw_obs = merged_pr.get("observation")
    if not isinstance(raw_obs, Mapping):
        return None
    rules: list[PolicyRule] = []
    raw_rules = raw_obs.get("policy_rules")
    if isinstance(raw_rules, Sequence) and not isinstance(raw_rules, (str, bytes)):
        for item in raw_rules:
            if not isinstance(item, Mapping):
                continue
            raw_kind = str(item.get("kind") or "").strip().lower()
            if raw_kind not in VALID_POLICY_KINDS:
                continue
            kind: PolicyKind = raw_kind  # type: ignore[assignment]
            rule = PolicyRule(
                kind=kind,
                name=str(item.get("name") or "").strip(),
                context_name=str(item.get("context_name") or "").strip(),
                context_genre=str(item.get("context_genre") or "").strip(),
                policy_type=str(item.get("policy_type") or "").strip(),
                label=str(item.get("label") or "").strip(),
            )
            if any((rule.name, rule.context_name, rule.context_genre, rule.policy_type)):
                rules.append(rule)

    trusted = _is_trusted_source(source)
    extensions: list[PolicyExtensionSpec] = []
    raw_exts = raw_obs.get("policy_extensions")
    if isinstance(raw_exts, Sequence) and not isinstance(raw_exts, (str, bytes)):
        for idx, item in enumerate(raw_exts):
            if not isinstance(item, Mapping):
                continue
            raw_cmd = item.get("command")
            if not isinstance(raw_cmd, Sequence) or isinstance(raw_cmd, (str, bytes)):
                continue
            cmd = tuple(str(part).strip() for part in raw_cmd if isinstance(part, str) and part.strip())
            if not cmd:
                continue
            ext_name = str(item.get("name") or f"extension-{idx + 1}").strip()
            raw_timeout = item.get("timeout_s", DEFAULT_EXTENSION_TIMEOUT_S)
            timeout_s = DEFAULT_EXTENSION_TIMEOUT_S
            if isinstance(raw_timeout, (int, float)) and type(raw_timeout) is not bool and math.isfinite(float(raw_timeout)):
                timeout_s = max(MIN_EXTENSION_TIMEOUT_S, min(MAX_EXTENSION_TIMEOUT_S, float(raw_timeout)))
            extensions.append(
                PolicyExtensionSpec(
                    name=ext_name,
                    command=cmd,
                    timeout_s=timeout_s,
                    required=bool(item.get("required", False)),
                    trusted=trusted,
                )
            )

    req_pairs: list[tuple[str, Any]] = []
    raw_reqs = raw_obs.get("requirements")
    if isinstance(raw_reqs, Mapping):
        for k, v in sorted(raw_reqs.items()):
            if isinstance(k, str) and k.strip():
                req_pairs.append((k.strip(), v))

    if not rules and not extensions and not req_pairs:
        return None
    return PolicyObservationConfig(
        rules=tuple(rules),
        extensions=tuple(extensions),
        requirements=tuple(req_pairs),
    )


def _sanitized_extension_env() -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(upper == prefix or upper.startswith(prefix + "_") for prefix in _SECRET_ENV_PREFIXES):
            continue
        cleaned[key] = value
    return cleaned


def _run_policy_extension(
    spec: PolicyExtensionSpec,
    request_doc: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    if not spec.trusted and not _allow_inrepo_extensions():
        return None, (
            f"untrusted_inrepo_policy_extension_refused: extension {spec.name!r} "
            f"requires trusted config or {ALLOW_INREPO_EXTENSIONS_ENV}=1"
        )
    encoded_in = json.dumps(request_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    try:
        proc = subprocess.run(  # noqa: S603 - explicit operator/plugin-configured policy extension command
            list(spec.command),
            input=encoded_in,
            capture_output=True,
            check=False,
            timeout=spec.timeout_s,
            env=_sanitized_extension_env(),
            **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, f"policy extension {spec.name!r} timed out after {spec.timeout_s}s"
    except OSError as exc:
        return None, f"policy extension {spec.name!r} failed to launch: {exc}"
    if proc.returncode != 0:
        err_tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = err_tail[-1][:200] if err_tail else f"exit code {proc.returncode}"
        return None, f"policy extension {spec.name!r} exited {proc.returncode}: {detail}"
    if len(proc.stdout) > MAX_EXTENSION_OUTPUT_BYTES:
        return None, f"policy extension {spec.name!r} output exceeded {MAX_EXTENSION_OUTPUT_BYTES} bytes"
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"policy extension {spec.name!r} emitted invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, f"policy extension {spec.name!r} output must be a JSON object"
    return parsed, ""


def _check_is_satisfied(check: Mapping[str, Any]) -> bool:
    raw = str(check.get("conclusion") or check.get("status") or "").strip().lower()
    return raw in _SATISFIED_STATES


def evaluate_pr_policies(
    checks_payload: dict[str, Any],
    *,
    policy_config: PolicyObservationConfig | None,
    status: Mapping[str, Any] | None = None,
    reviewers: Sequence[Mapping[str, Any]] = (),
    allow_exec: bool = True,
) -> dict[str, Any]:
    """Classify checks with declarative rules and run configured policy extensions."""
    if policy_config is None:
        return checks_payload

    out = dict(checks_payload)
    raw_checks = checks_payload.get("checks")
    classified_checks: list[dict[str, Any]] = []
    if isinstance(raw_checks, list):
        for item in raw_checks:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            for rule in policy_config.rules:
                if rule.matches(row):
                    row["policy_kind"] = rule.kind
                    if rule.label:
                        row["policy_label"] = rule.label
                    break
            classified_checks.append(row)
    out["checks"] = classified_checks

    human_gates: list[dict[str, Any]] = []
    composite_policies: list[dict[str, Any]] = []
    actionable_blocking: list[dict[str, Any]] = []

    for row in classified_checks:
        pkind = str(row.get("policy_kind") or "")
        satisfied = _check_is_satisfied(row)
        is_blocking = bool(row.get("is_blocking", row.get("kind") == "ado_status"))
        entry = {
            "name": str(row.get("name") or ""),
            "status": str(row.get("status") or ""),
            "satisfied": satisfied,
            "is_blocking": is_blocking,
            "kind": pkind or str(row.get("kind") or ""),
        }
        if pkind == "human":
            human_gates.append(entry)
        elif pkind == "composite":
            composite_policies.append(entry)
        elif not satisfied and is_blocking and pkind not in {"informational", "advisory"}:
            actionable_blocking.append(entry)

    ext_gates: list[dict[str, Any]] = []
    ext_barriers: list[dict[str, Any]] = []
    ext_warnings: list[str] = []
    ext_errors: list[dict[str, str]] = []

    if allow_exec and policy_config.extensions:
        request_doc: dict[str, Any] = {
            "schema": EXTENSION_PROTOCOL_SCHEMA,
            "repo": str(checks_payload.get("repo") or ""),
            "number": checks_payload.get("number"),
            "provider": str(checks_payload.get("provider") or ""),
            "head_sha": str(checks_payload.get("head_sha") or ""),
            "state": str(checks_payload.get("state") or ""),
            "checks": classified_checks,
            "requirements": policy_config.requirements_dict(),
            "reviewers": [dict(r) for r in reviewers if isinstance(r, Mapping)],
            "status": dict(status) if isinstance(status, Mapping) else None,
        }
        for spec in policy_config.extensions:
            parsed, err = _run_policy_extension(spec, request_doc)
            if err or parsed is None:
                ext_errors.append({"extension": spec.name, "error": err or "unknown error"})
                continue
            for cls in parsed.get("classifications") or []:
                if not isinstance(cls, dict):
                    continue
                target_name = str(cls.get("name") or "").strip().casefold()
                cls_kind = str(cls.get("kind") or "").strip().lower()
                if not target_name or cls_kind not in VALID_POLICY_KINDS:
                    continue
                for row in classified_checks:
                    if str(row.get("name") or "").strip().casefold() == target_name:
                        row["policy_kind"] = cls_kind
            for gate in parsed.get("gates") or []:
                if isinstance(gate, dict):
                    g = dict(gate)
                    g.setdefault("extension", spec.name)
                    ext_gates.append(g)
            for barrier in parsed.get("barriers") or []:
                if isinstance(barrier, dict):
                    b = dict(barrier)
                    b.setdefault("extension", spec.name)
                    ext_barriers.append(b)
            for warn in parsed.get("warnings") or []:
                if isinstance(warn, str) and warn.strip():
                    ext_warnings.append(f"[{spec.name}] {warn.strip()}")

    unsatisfied_human_gates = [g for g in human_gates if not g["satisfied"]] + [
        g for g in ext_gates if str(g.get("kind") or "").lower() == "human" and not bool(g.get("satisfied", False))
    ]
    unsatisfied_non_human_ext_gates = [
        g for g in ext_gates
        if str(g.get("kind") or "").lower() not in {"human", "informational", "advisory"}
        and not bool(g.get("satisfied", False))
    ]
    active_barriers = [b for b in ext_barriers if bool(b.get("active", False))]
    policies_known = checks_payload.get("policy_evaluations_available") is not False

    only_human_remaining = (
        policies_known
        and not ext_errors
        and not actionable_blocking
        and not unsatisfied_non_human_ext_gates
        and not active_barriers
        and bool(unsatisfied_human_gates)
    )

    out["policy_summary"] = {
        "schema": EXTENSION_PROTOCOL_SCHEMA,
        "requirements": policy_config.requirements_dict(),
        "human_gates": human_gates,
        "composite_policies": composite_policies,
        "actionable_blocking": actionable_blocking,
        "extension_gates": ext_gates,
        "barriers": ext_barriers,
        "warnings": ext_warnings,
        "extension_errors": ext_errors,
        "only_human_gates_remaining": only_human_remaining,
    }
    return out


__all__ = [
    "ALLOW_INREPO_EXTENSIONS_ENV",
    "DEFAULT_EXTENSION_TIMEOUT_S",
    "EXTENSION_PROTOCOL_SCHEMA",
    "MAX_EXTENSION_OUTPUT_BYTES",
    "PolicyExtensionSpec",
    "PolicyKind",
    "PolicyObservationConfig",
    "PolicyRule",
    "VALID_POLICY_KINDS",
    "evaluate_pr_policies",
    "extract_policy_observation_config",
]
