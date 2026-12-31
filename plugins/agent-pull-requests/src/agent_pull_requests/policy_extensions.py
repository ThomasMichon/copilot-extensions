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
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agent_procutil import SyncProcessLaunchError
from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import (
    OutputLimitExceeded,
    OwnedCleanupError,
    run_caller_owned,
)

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

_SATISFIED_STATES: frozenset[str] = frozenset({
    "approved",
    "neutral",
    "notapplicable",
    "skipped",
    "succeeded",
    "success",
})
_DEFAULT_BLOCKING_KINDS: frozenset[str] = frozenset({
    "ado_status",
    "check_run",
    "commit_status",
    "status_context",
    "status",
})
_SECRET_ENV_PREFIXES: tuple[str, ...] = (
    "GH_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GITEA_TOKEN",
    "AZURE_DEVOPS_EXT_PAT",
    "SYSTEM_ACCESSTOKEN",
    "AGENT_VAULT_PASSWORD",
    "AGENT_VAULT_TOKEN",
)
_TRUSTED_CONFIG_SOURCES: frozenset[str] = frozenset({
    "machine-local",
    "project",
    "registry",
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
    policy_id: str = ""
    context_name: str = ""
    context_genre: str = ""
    policy_type: str = ""
    label: str = ""

    def matches(self, check: Mapping[str, Any]) -> bool:
        """Return True iff ``check`` matches all non-empty selectors on this rule."""
        if not any((
            self.name, self.policy_id, self.context_name, self.context_genre, self.policy_type,
        )):
            return False
        chk_name = str(check.get("name") or "").strip().casefold()
        chk_id = str(check.get("policy_id") or check.get("id") or "").strip().casefold()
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
        if self.policy_id:
            if chk_id != self.policy_id.strip().casefold():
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
            chk_ptype_id = str(check.get("policy_type_id") or "").strip().casefold()
            if target_pt not in {c for c in (chk_ptype, chk_ptype_id) if c}:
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
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PolicyObservationConfig:
    """Immutable parsed PR observation policy rules, extensions, and requirements."""

    rules: tuple[PolicyRule, ...] = ()
    extensions: tuple[PolicyExtensionSpec, ...] = ()
    requirements: tuple[tuple[str, Any], ...] = ()
    config_errors: tuple[dict[str, str], ...] = ()

    def requirements_dict(self) -> dict[str, Any]:
        return dict(self.requirements)


def _is_trusted_source(source: str) -> bool:
    norm = source.strip().lower()
    if norm in _TRUSTED_CONFIG_SOURCES:
        return True
    if norm.startswith(("machine", "project", "registry", "related", "global", "plugin")):
        return True
    return False


def _allow_inrepo_extensions() -> bool:
    raw = os.environ.get(ALLOW_INREPO_EXTENSIONS_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _inrepo_extension_keys(inrepo_pr: Mapping[str, Any] | None) -> set[tuple[str, ...]]:
    """Return command tuples originating from in-repo committed config so they never inherit trust."""
    keys: set[tuple[str, ...]] = set()
    if not isinstance(inrepo_pr, Mapping):
        return keys
    raw_obs = inrepo_pr.get("observation")
    if not isinstance(raw_obs, Mapping):
        return keys
    raw_exts = raw_obs.get("policy_extensions")
    if isinstance(raw_exts, Sequence) and not isinstance(raw_exts, (str, bytes)):
        for item in raw_exts:
            if not isinstance(item, Mapping):
                continue
            raw_cmd = item.get("command")
            if isinstance(raw_cmd, Sequence) and not isinstance(raw_cmd, (str, bytes)):
                cmd = tuple(str(p).strip() for p in raw_cmd if isinstance(p, str) and p.strip())
                if cmd:
                    keys.add(cmd)
    return keys


def extract_policy_observation_config(
    merged_pr: Mapping[str, Any],
    *,
    source: str = "",
    policy_extensions_source: str = "",
    inrepo_pr: Mapping[str, Any] | None = None,
) -> PolicyObservationConfig | None:
    """Parse ``pr.observation.{policy_rules,policy_extensions,requirements}`` into an immutable config."""
    raw_obs = merged_pr.get("observation")
    if not isinstance(raw_obs, Mapping):
        return None
    if raw_obs.get("enabled") is False:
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
                policy_id=str(item.get("policy_id") or "").strip(),
                context_name=str(item.get("context_name") or "").strip(),
                context_genre=str(item.get("context_genre") or "").strip(),
                policy_type=str(item.get("policy_type") or "").strip(),
                label=str(item.get("label") or "").strip(),
            )
            if any((
                rule.name, rule.policy_id, rule.context_name, rule.context_genre, rule.policy_type,
            )):
                rules.append(rule)

    has_explicit_ext_provenance = bool(policy_extensions_source.strip())
    effective_ext_source = policy_extensions_source if has_explicit_ext_provenance else source
    layer_trusted = _is_trusted_source(effective_ext_source)
    untrusted_inrepo_cmds = (
        set() if has_explicit_ext_provenance else _inrepo_extension_keys(inrepo_pr)
    )
    extensions: list[PolicyExtensionSpec] = []
    config_errors: list[dict[str, str]] = []
    raw_exts = raw_obs.get("policy_extensions")
    if raw_exts is not None:
        if not isinstance(raw_exts, Sequence) or isinstance(raw_exts, (str, bytes)):
            config_errors.append({
                "extension": "policy_extensions",
                "error": "malformed policy_extensions configuration (expected a list)",
            })
        else:
            for idx, item in enumerate(raw_exts):
                if not isinstance(item, Mapping):
                    config_errors.append({
                        "extension": f"extension-{idx + 1}",
                        "error": "malformed policy_extension entry (expected a mapping)",
                    })
                    continue
                ext_name = str(item.get("name") or f"extension-{idx + 1}").strip()
                raw_cmd = item.get("command")
                if not isinstance(raw_cmd, Sequence) or isinstance(raw_cmd, (str, bytes)):
                    config_errors.append({
                        "extension": ext_name,
                        "error": "malformed policy_extension command (expected a non-empty list of strings)",
                    })
                    continue
                cmd = tuple(str(part).strip() for part in raw_cmd if isinstance(part, str) and part.strip())
                if not cmd or len(cmd) != len(raw_cmd):
                    config_errors.append({
                        "extension": ext_name,
                        "error": "malformed policy_extension command (must contain non-empty strings)",
                    })
                    continue
                raw_timeout = item.get("timeout_s", DEFAULT_EXTENSION_TIMEOUT_S)
                timeout_s = DEFAULT_EXTENSION_TIMEOUT_S
                if isinstance(raw_timeout, (int, float)) and type(raw_timeout) is not bool and math.isfinite(float(raw_timeout)):
                    timeout_s = max(MIN_EXTENSION_TIMEOUT_S, min(MAX_EXTENSION_TIMEOUT_S, float(raw_timeout)))
                raw_env = item.get("env")
                env_pairs: list[tuple[str, str]] = []
                if raw_env is not None:
                    if not isinstance(raw_env, Mapping) or len(raw_env) > 64:
                        config_errors.append({
                            "extension": ext_name,
                            "error": "malformed policy_extension env (expected a bounded mapping of strings)",
                        })
                        continue
                    env_invalid = False
                    for env_key, env_val in sorted(raw_env.items()):
                        if (
                            not isinstance(env_key, str) or not env_key.strip() or len(env_key) > 128
                            or not isinstance(env_val, str) or len(env_val) > 1024
                        ):
                            env_invalid = True
                            break
                        env_pairs.append((env_key.strip(), env_val))
                    if env_invalid:
                        config_errors.append({
                            "extension": ext_name,
                            "error": "malformed policy_extension env (keys and values must be bounded strings)",
                        })
                        continue
                is_trusted = layer_trusted and (cmd not in untrusted_inrepo_cmds)
                extensions.append(
                    PolicyExtensionSpec(
                        name=ext_name,
                        command=cmd,
                        timeout_s=timeout_s,
                        required=bool(item.get("required", False)),
                        trusted=is_trusted,
                        env=tuple(env_pairs),
                    )
                )

    req_pairs: list[tuple[str, Any]] = []
    raw_reqs = raw_obs.get("requirements")
    if isinstance(raw_reqs, Mapping):
        for k, v in sorted(raw_reqs.items()):
            if isinstance(k, str) and k.strip():
                req_pairs.append((k.strip(), v))

    if not rules and not extensions and not req_pairs and not config_errors:
        return None
    return PolicyObservationConfig(
        rules=tuple(rules),
        extensions=tuple(extensions),
        requirements=tuple(req_pairs),
        config_errors=tuple(config_errors),
    )


def _sanitized_extension_env(
    extra_secret_envs: Sequence[str] = (),
    overrides: Sequence[tuple[str, str]] = (),
) -> dict[str, str]:
    explicit_strip = {s.strip().upper() for s in extra_secret_envs if isinstance(s, str) and s.strip()}
    merged = dict(os.environ)
    for key, value in overrides:
        merged[key] = value
    cleaned: dict[str, str] = {}
    for key, value in merged.items():
        upper = key.upper()
        if upper in explicit_strip:
            continue
        if any(upper == prefix or upper.startswith(prefix + "_") for prefix in _SECRET_ENV_PREFIXES):
            continue
        cleaned[key] = value
    return cleaned


def _run_policy_extension(
    spec: PolicyExtensionSpec,
    request_doc: Mapping[str, Any],
    *,
    extra_secret_envs: Sequence[str] = (),
) -> tuple[dict[str, Any] | None, str]:
    if not spec.trusted and not _allow_inrepo_extensions():
        return None, (
            f"untrusted_inrepo_policy_extension_refused: extension {spec.name!r} "
            f"requires trusted config or {ALLOW_INREPO_EXTENSIONS_ENV}=1"
        )
    encoded_in = json.dumps(request_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    cleanup_reserve = min(2.0, max(0.5, spec.timeout_s * 0.25))
    budget = OwnedExecutionBudget.from_timeout(
        spec.timeout_s + cleanup_reserve,
        cleanup_reserve=cleanup_reserve,
    )
    try:
        completed = run_caller_owned(
            list(spec.command),
            timeout=spec.timeout_s,
            max_stdout_bytes=MAX_EXTENSION_OUTPUT_BYTES,
            max_stderr_bytes=65_536,
            input_bytes=encoded_in,
            binary=True,
            env=_sanitized_extension_env(extra_secret_envs, overrides=spec.env),
            budget=budget,
        )
    except subprocess.TimeoutExpired:
        return None, f"policy extension {spec.name!r} timed out after {spec.timeout_s}s"
    except OutputLimitExceeded as exc:
        return None, f"policy extension {spec.name!r} {exc.stream} exceeded {exc.limit} bytes"
    except OwnedCleanupError as exc:
        # Preserve native process/Job/worker custody per agent_procutil contract:
        # attempt bounded settlement within the existing budget, and re-raise if unsettled
        # so no subsequent extensions launch while cleanup remains unconfirmed.
        if time.monotonic() < budget.deadline:
            try:
                exc.retry_cleanup(deadline=budget.deadline)
            except BaseException:
                raise exc from None
            return None, f"policy extension {spec.name!r} failed and required cleanup settlement"
        raise
    except (OSError, SyncProcessLaunchError, ValueError) as exc:
        return None, f"policy extension {spec.name!r} failed to launch: {exc}"

    stdout_bytes = completed.stdout if isinstance(completed.stdout, bytes) else b""
    stderr_bytes = completed.stderr if isinstance(completed.stderr, bytes) else b""
    if completed.returncode != 0:
        err_tail = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
        detail = err_tail[-1][:200] if err_tail else f"exit code {completed.returncode}"
        return None, f"policy extension {spec.name!r} exited {completed.returncode}: {detail}"
    try:
        parsed = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"policy extension {spec.name!r} emitted invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, f"policy extension {spec.name!r} output must be a JSON object"
    return parsed, ""


def _validate_extension_payload(
    spec_name: str, parsed: Mapping[str, Any],
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[dict[str, Any]], list[str], str]:
    cls_out: list[dict[str, str]] = []
    gates_out: list[dict[str, Any]] = []
    barriers_out: list[dict[str, Any]] = []
    warnings_out: list[str] = []

    raw_cls = parsed.get("classifications", [])
    if not isinstance(raw_cls, list):
        return [], [], [], [], f"policy extension {spec_name!r} 'classifications' must be a list"
    for item in raw_cls:
        if not isinstance(item, dict):
            return [], [], [], [], f"policy extension {spec_name!r} classification item must be an object"
        cname = item.get("name")
        ckind = item.get("kind")
        if not isinstance(cname, str) or not cname.strip() or not isinstance(ckind, str) or ckind.strip().lower() not in VALID_POLICY_KINDS:
            return [], [], [], [], f"policy extension {spec_name!r} invalid classification item"
        cls_out.append({"name": cname.strip(), "kind": ckind.strip().lower()})

    raw_gates = parsed.get("gates", [])
    if not isinstance(raw_gates, list):
        return [], [], [], [], f"policy extension {spec_name!r} 'gates' must be a list"
    for item in raw_gates:
        if not isinstance(item, dict) or type(item.get("satisfied")) is not bool:
            return [], [], [], [], f"policy extension {spec_name!r} gate requires boolean 'satisfied'"
        g = dict(item)
        g.setdefault("extension", spec_name)
        gates_out.append(g)

    raw_barriers = parsed.get("barriers", [])
    if not isinstance(raw_barriers, list):
        return [], [], [], [], f"policy extension {spec_name!r} 'barriers' must be a list"
    for item in raw_barriers:
        if not isinstance(item, dict) or type(item.get("active")) is not bool:
            return [], [], [], [], f"policy extension {spec_name!r} barrier requires boolean 'active'"
        b = dict(item)
        b.setdefault("extension", spec_name)
        barriers_out.append(b)

    raw_warns = parsed.get("warnings", [])
    if not isinstance(raw_warns, list) or any(not isinstance(w, str) for w in raw_warns):
        return [], [], [], [], f"policy extension {spec_name!r} 'warnings' must be a list of strings"
    for w in raw_warns:
        if w.strip():
            warnings_out.append(f"[{spec_name}] {w.strip()}")

    return cls_out, gates_out, barriers_out, warnings_out, ""


def _check_is_satisfied(check: Mapping[str, Any]) -> bool:
    raw = str(check.get("conclusion") or check.get("status") or "").strip().lower()
    return raw in _SATISFIED_STATES


def _extension_gate_is_blocking(gate: Mapping[str, Any]) -> bool:
    """Return effective blocking status for an extension gate, honoring explicit bool overrides."""
    raw = gate.get("is_blocking")
    if type(raw) is bool:
        return raw
    gate_kind = str(gate.get("kind") or "").strip().lower()
    return gate_kind not in {"informational", "advisory"}


def effective_check_is_blocking(check: Mapping[str, Any]) -> bool:
    """Compute effective blocking status after applying any ``policy_kind`` classification."""
    pkind = str(check.get("policy_kind") or "").strip().lower()
    if pkind == "blocking":
        return True
    if pkind in {"informational", "advisory"}:
        return False
    return bool(check.get("is_blocking", check.get("kind") in _DEFAULT_BLOCKING_KINDS))


def _partition_classified_checks(
    classified_checks: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    human_gates: list[dict[str, Any]] = []
    composite_policies: list[dict[str, Any]] = []
    actionable_blocking: list[dict[str, Any]] = []
    for row in classified_checks:
        pkind = str(row.get("policy_kind") or "")
        satisfied = _check_is_satisfied(row)
        is_blocking = effective_check_is_blocking(row)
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
    return human_gates, composite_policies, actionable_blocking


def evaluate_pr_policies(
    checks_payload: dict[str, Any],
    *,
    policy_config: PolicyObservationConfig | None,
    status: Mapping[str, Any] | None = None,
    reviewers: Sequence[Mapping[str, Any]] = (),
    extra_secret_envs: Sequence[str] = (),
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

    ext_gates: list[dict[str, Any]] = []
    ext_barriers: list[dict[str, Any]] = []
    ext_warnings: list[str] = []
    ext_errors: list[dict[str, str]] = [dict(e) for e in policy_config.config_errors]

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
            parsed, err = _run_policy_extension(
                spec, request_doc, extra_secret_envs=extra_secret_envs,
            )
            if err or parsed is None:
                ext_errors.append({"extension": spec.name, "error": err or "unknown error"})
                continue
            cls_items, g_items, b_items, w_items, val_err = _validate_extension_payload(
                spec.name, parsed,
            )
            if val_err:
                ext_errors.append({"extension": spec.name, "error": val_err})
                continue
            for cls in cls_items:
                target_name = cls["name"].casefold()
                for row in classified_checks:
                    if str(row.get("name") or "").strip().casefold() == target_name:
                        row["policy_kind"] = cls["kind"]
            ext_gates.extend(g_items)
            ext_barriers.extend(b_items)
            ext_warnings.extend(w_items)

    # Compute summary lists AFTER extension classifications have been applied.
    human_gates, composite_policies, actionable_blocking = _partition_classified_checks(
        classified_checks,
    )

    unsatisfied_human_gates = [g for g in human_gates if not g["satisfied"]] + [
        g for g in ext_gates
        if str(g.get("kind") or "").strip().lower() == "human"
        and _extension_gate_is_blocking(g)
        and not bool(g.get("satisfied", False))
    ]
    unsatisfied_non_human_ext_gates = [
        g for g in ext_gates
        if str(g.get("kind") or "").strip().lower() != "human"
        and _extension_gate_is_blocking(g)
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


def policy_summary_check_rows(
    repo: str, number: int, head_sha: str, rollup_state: str, payload: Mapping[str, Any],
) -> list[dict[str, object]]:
    """Build synthetic check rows for policy extension errors, active barriers, and gates."""
    summary = payload.get("policy_summary")
    if not isinstance(summary, Mapping):
        return []
    extra: list[dict[str, object]] = []
    for err in summary.get("extension_errors") or []:
        if isinstance(err, Mapping):
            extra.append({
                "repo": repo, "number": number, "head_sha": head_sha, "rollup_state": rollup_state,
                "name": f"policy-extension:{err.get('extension', 'unknown')}", "kind": "policy_extension_error",
                "status": "ERROR", "conclusion": "ERROR", "details_url": "",
                "description": str(err.get("error") or ""), "is_blocking": True,
            })
    for barrier in summary.get("barriers") or []:
        if isinstance(barrier, Mapping) and barrier.get("active") is True:
            extra.append({
                "repo": repo, "number": number, "head_sha": head_sha, "rollup_state": rollup_state,
                "name": str(barrier.get("id") or "policy-barrier"), "kind": "policy_barrier",
                "status": "ACTIVE", "conclusion": "BLOCKED", "details_url": "",
                "description": str(barrier.get("summary") or ""), "is_blocking": True,
            })
    for gate in summary.get("extension_gates") or []:
        if not isinstance(gate, Mapping):
            continue
        satisfied = bool(gate.get("satisfied", False))
        gate_kind = str(gate.get("kind") or "").strip().lower() or "blocking"
        is_blocking = _extension_gate_is_blocking(gate)
        desc = str(
            gate.get("summary")
            or gate.get("reason")
            or gate.get("detail")
            or gate.get("description")
            or ""
        )
        extra.append({
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "rollup_state": rollup_state,
            "name": str(gate.get("name") or gate.get("id") or f"policy-gate:{gate.get('extension', 'unknown')}"),
            "kind": "policy_gate",
            "policy_kind": gate_kind,
            "satisfied": satisfied,
            "status": "SATISFIED" if satisfied else "UNSATISFIED",
            "conclusion": "SATISFIED" if satisfied else "UNSATISFIED",
            "details_url": str(gate.get("details_url") or gate.get("url") or ""),
            "description": desc,
            "is_blocking": is_blocking,
        })
    return extra


_STATUS_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "state",
    "isDraft",
    "author",
    "reviewDecision",
    "mergeable",
    "mergeStateStatus",
    "headRefName",
    "baseRefName",
    "headRefOid",
    "labels",
    "autoComplete",
    "iteration_id",
    "approval_head_verified",
    "approval_stale",
)


def normalize_policy_status_and_reviewers(
    status: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Extract a compact secret-free status snapshot and normalized reviewer list for extensions."""
    if not isinstance(status, Mapping):
        return None, []
    status_doc = {k: status[k] for k in _STATUS_SNAPSHOT_FIELDS if k in status}
    raw_reviewers = status.get("reviewers")
    reviewers = (
        [dict(r) for r in raw_reviewers if isinstance(r, Mapping)]
        if isinstance(raw_reviewers, Sequence) and not isinstance(raw_reviewers, (str, bytes))
        else []
    )
    return (status_doc or None), reviewers


def ensure_checks_policy_evaluated(
    payload: dict[str, Any],
    *,
    config: Any,
    driver: Any = None,
    repo: str = "",
    number: int = 0,
    status: Mapping[str, Any] | None = None,
    token: Any = None,
) -> dict[str, Any]:
    """Shared checks-read boundary: apply PR policy rules/extensions once with status & reviewers."""
    policy_config = getattr(config, "policy_config", None)
    if policy_config is None or "policy_summary" in payload:
        return payload
    resolved_status: Mapping[str, Any] | None = status
    status_error = ""
    if resolved_status is None and policy_config.extensions and driver is not None:
        get_status = getattr(driver, "get_status", None)
        if callable(get_status):
            tok_kwargs: dict[str, Any] = {"token": token} if token is not None else {}
            try:
                candidate = get_status(repo, number, config=config, **tok_kwargs)
            except Exception as exc:
                status_error = f"status unavailable: {exc}"
            else:
                if isinstance(candidate, Mapping):
                    resolved_status = candidate
                else:
                    status_error = "status unavailable: provider returned non-mapping status"
    status_doc, reviewers = normalize_policy_status_and_reviewers(resolved_status)
    if not status_error and policy_config.extensions and resolved_status is not None:
        if bool(resolved_status.get("reviewers_truncated")):
            status_error = "reviewer roster is truncated"
        else:
            checks_head = str(payload.get("head_sha") or "").strip().casefold()
            status_head = str(
                (status_doc or {}).get("headRefOid")
                or resolved_status.get("head_sha")
                or ""
            ).strip().casefold()
            if checks_head and status_head and checks_head != status_head:
                status_error = f"head mismatch: checks={checks_head} vs status={status_head}"
    token_env = str(getattr(config, "token_env", "") or "").strip()
    if status_error:
        evaluated = evaluate_pr_policies(
            payload,
            policy_config=policy_config,
            status=None,
            reviewers=(),
            extra_secret_envs=(token_env,) if token_env else (),
            allow_exec=False,
        )
        summary = evaluated.get("policy_summary")
        if isinstance(summary, dict):
            summary["extension_errors"] = [
                *list(summary.get("extension_errors") or ()),
                {"extension": "status-snapshot", "error": status_error},
            ]
            summary["only_human_gates_remaining"] = False
        return evaluated
    return evaluate_pr_policies(
        payload,
        policy_config=policy_config,
        status=status_doc,
        reviewers=reviewers,
        extra_secret_envs=(token_env,) if token_env else (),
    )


def read_checks_with_policies(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: Any,
    status: Mapping[str, Any] | None = None,
    token: Any = None,
) -> dict[str, Any]:
    """Fetch PR checks through ``driver`` and evaluate configured policy rules/extensions once."""
    resolved_tok = token
    if resolved_tok is None:
        resolver = getattr(driver, "resolve_token", None)
        if callable(resolver):
            resolved_tok = resolver(config)
    tok_kwargs: dict[str, Any] = {"token": resolved_tok} if resolved_tok is not None else {}
    payload = driver.get_checks(repo, number, config=config, **tok_kwargs)
    return ensure_checks_policy_evaluated(
        payload,
        config=config,
        driver=driver,
        repo=repo,
        number=number,
        status=status,
        token=resolved_tok,
    )


__all__ = [
    "ALLOW_INREPO_EXTENSIONS_ENV",
    "DEFAULT_EXTENSION_TIMEOUT_S",
    "EXTENSION_PROTOCOL_SCHEMA",
    "MAX_EXTENSION_OUTPUT_BYTES",
    "VALID_POLICY_KINDS",
    "PolicyExtensionSpec",
    "PolicyKind",
    "PolicyObservationConfig",
    "PolicyRule",
    "effective_check_is_blocking",
    "ensure_checks_policy_evaluated",
    "evaluate_pr_policies",
    "extract_policy_observation_config",
    "normalize_policy_status_and_reviewers",
    "policy_summary_check_rows",
    "read_checks_with_policies",
]
