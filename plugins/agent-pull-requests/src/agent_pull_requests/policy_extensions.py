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
import threading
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
    config_errors: tuple[dict[str, str], ...] = ()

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
    inrepo_pr: Mapping[str, Any] | None = None,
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

    layer_trusted = _is_trusted_source(source)
    untrusted_inrepo_cmds = _inrepo_extension_keys(inrepo_pr)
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
                is_trusted = layer_trusted and (cmd not in untrusted_inrepo_cmds)
                extensions.append(
                    PolicyExtensionSpec(
                        name=ext_name,
                        command=cmd,
                        timeout_s=timeout_s,
                        required=bool(item.get("required", False)),
                        trusted=is_trusted,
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


def _sanitized_extension_env(extra_secret_envs: Sequence[str] = ()) -> dict[str, str]:
    explicit_strip = {s.strip().upper() for s in extra_secret_envs if isinstance(s, str) and s.strip()}
    cleaned: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in explicit_strip:
            continue
        if any(upper == prefix or upper.startswith(prefix + "_") for prefix in _SECRET_ENV_PREFIXES):
            continue
        cleaned[key] = value
    return cleaned


def _read_bounded(stream: Any, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = stream.read(min(16_384, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            truncated = True
            break
    return b"".join(chunks)[:limit], truncated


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
    try:
        proc = subprocess.Popen(  # noqa: S603 - explicit operator/plugin-configured policy extension command
            list(spec.command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_sanitized_extension_env(extra_secret_envs),
            **no_window_kwargs(),
        )
    except OSError as exc:
        return None, f"policy extension {spec.name!r} failed to launch: {exc}"

    out_holder: list[tuple[bytes, bool]] = []
    err_holder: list[tuple[bytes, bool]] = []

    def _drain_out() -> None:
        assert proc.stdout is not None
        out_holder.append(_read_bounded(proc.stdout, MAX_EXTENSION_OUTPUT_BYTES))

    def _drain_err() -> None:
        assert proc.stderr is not None
        err_holder.append(_read_bounded(proc.stderr, 65_536))

    t_out = threading.Thread(target=_drain_out, daemon=True)
    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_out.start()
    t_err.start()
    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(encoded_in)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.wait(timeout=spec.timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
        return None, f"policy extension {spec.name!r} timed out after {spec.timeout_s}s"
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    stdout_bytes, stdout_truncated = out_holder[0] if out_holder else (b"", False)
    stderr_bytes, _ = err_holder[0] if err_holder else (b"", False)
    if stdout_truncated:
        return None, f"policy extension {spec.name!r} output exceeded {MAX_EXTENSION_OUTPUT_BYTES} bytes"
    if proc.returncode != 0:
        err_tail = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
        detail = err_tail[-1][:200] if err_tail else f"exit code {proc.returncode}"
        return None, f"policy extension {spec.name!r} exited {proc.returncode}: {detail}"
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


def _partition_classified_checks(
    classified_checks: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    human_gates: list[dict[str, Any]] = []
    composite_policies: list[dict[str, Any]] = []
    actionable_blocking: list[dict[str, Any]] = []
    for row in classified_checks:
        pkind = str(row.get("policy_kind") or "")
        satisfied = _check_is_satisfied(row)
        is_blocking = bool(row.get("is_blocking", row.get("kind") in {"ado_status", "check_run", "status_context", "status"}))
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


def policy_summary_check_rows(
    repo: str, number: int, head_sha: str, rollup_state: str, payload: Mapping[str, Any],
) -> list[dict[str, object]]:
    """Build synthetic check rows for policy extension errors and active barriers."""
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
    return extra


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
    "policy_summary_check_rows",
]
