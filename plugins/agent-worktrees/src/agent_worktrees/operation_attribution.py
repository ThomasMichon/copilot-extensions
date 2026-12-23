"""Endpoint-scoped idempotent operation cache for automatic source attribution."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from . import auto_attribution as core
from . import config as cfg
from . import pr_config


def is_strict_encrypted_required(environ: Mapping[str, str] | None = None) -> bool:
    from . import identity_github, identity_marker

    if identity_marker.is_encrypted_identity_required():
        return True
    if environ is not None:
        val = environ.get(identity_github.REQUIRE_ENCRYPTED_ENV, "").strip().lower()
        if val in {"1", "true", "yes", "on"}:
            return True
    return False


def preflight_strict_codename(
    record: object,
    *,
    source_attribution_configured: bool,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    if not is_strict_encrypted_required(environ):
        return None
    from . import identity_github, identity_marker, tracking

    rec = record if isinstance(record, tracking.WorktreeRecord) else None
    prev = os.environ.get(identity_github.REQUIRE_ENCRYPTED_ENV)
    need_temp = not identity_marker.is_encrypted_identity_required()
    if need_temp:
        os.environ[identity_github.REQUIRE_ENCRYPTED_ENV] = "1"
    try:
        return identity_marker.preflight_codename_encryption(
            rec,
            effective_attribution="codename",
            source_attribution_configured=source_attribution_configured,
        )
    finally:
        if need_temp:
            if prev is None:
                os.environ.pop(identity_github.REQUIRE_ENCRYPTED_ENV, None)
            else:
                os.environ[identity_github.REQUIRE_ENCRYPTED_ENV] = prev


def resolve_project_default_slug(
    project: str | None, active_cfg: cfg.Config | None = None
) -> str:
    """Resolve the qualified ``owner/name`` slug configured for ``project``."""
    if not project:
        return ""
    proj_cfg = core._load_project_cfg(project, active_cfg)
    if proj_cfg is not None:
        slug = (proj_cfg.default_repo.pr.repository or "").strip()
        if slug:
            return slug
    try:
        from . import repos

        reg = repos.read_registry()
        entry = reg.repos.get(project)
        if entry is not None and entry.remote:
            return core._remote_slug(entry.remote)
    except Exception:
        pass
    return ""


def pr_matches_target(
    pr: object,
    owner_project: str | None,
    norm_slug: str,
    target_host: str,
    *,
    project_slug: str = "",
) -> bool:
    """Match ``pr`` against ``norm_slug`` and ``target_host``, normalizing legacy bindings."""
    from . import tracking

    if not isinstance(pr, tracking.PRRecord):
        return False
    raw_repo = (pr.repo or "").strip()
    eff_slug = raw_repo
    if not raw_repo:
        eff_slug = project_slug
    elif (
        "/" not in raw_repo
        and owner_project
        and raw_repo.casefold() == owner_project.strip().casefold()
    ):
        if not project_slug:
            return False
        eff_slug = project_slug
    if eff_slug and eff_slug.casefold() != norm_slug:
        return False
    return core._pr_matches_host(pr, target_host, repo_slug_override=(eff_slug or norm_slug))


def select_branch_pr_or_owner(
    records: list[object],
    norm_slug: str,
    clean_head: str,
    *,
    target_host: str,
    eff_include_branch_pr: bool,
    target_project: str | None = None,
    project_slug: str = "",
) -> tuple[object, object]:
    """Select ``(source_rec, matched_pr)`` for ``head_branch``, preferring active owners."""
    from . import tracking

    active_pr: tuple[tracking.WorktreeRecord, tracking.PRRecord] | None = None
    retired_pr: tuple[tracking.WorktreeRecord, tracking.PRRecord] | None = None
    terminal_pr: tuple[tracking.WorktreeRecord, tracking.PRRecord] | None = None
    active_branch: tracking.WorktreeRecord | None = None
    retired_branch: tracking.WorktreeRecord | None = None
    for item in records:
        if not isinstance(item, tracking.WorktreeRecord):
            continue
        rec_proj = item.repo or target_project
        for pr in item.prs:
            if pr.branch == clean_head and pr_matches_target(
                pr,
                rec_proj,
                norm_slug,
                target_host,
                project_slug=project_slug,
            ):
                is_terminal = (
                    bool(pr.closed_at)
                    or pr.provider_confirmed_terminal
                    or str(pr.state or "").strip().lower() in {"closed", "merged"}
                )
                if not is_terminal:
                    if item.status == "active" and active_pr is None:
                        active_pr = (item, pr)
                    elif retired_pr is None:
                        retired_pr = (item, pr)
                elif terminal_pr is None:
                    terminal_pr = (item, pr)
        if item.branch == clean_head:
            if item.status == "active" and active_branch is None:
                active_branch = item
            elif retired_branch is None:
                retired_branch = item
    if eff_include_branch_pr and active_pr is not None:
        return active_pr
    if active_branch is not None:
        return active_branch, None
    if active_pr is not None:
        return active_pr[0], None
    if eff_include_branch_pr and retired_pr is not None:
        return retired_pr
    if retired_branch is not None:
        return retired_branch, None
    if retired_pr is not None:
        return retired_pr[0], None
    if terminal_pr is not None:
        return terminal_pr[0], None
    return None, None


def match_explicit_repo_pr(
    rec: object,
    target_slug: str,
    *,
    pr_number: int | None,
    head_branch: str | None,
    target_host: str,
    include_branch_pr: bool,
) -> object:
    """Match a cross-project ``PRRecord`` on ``rec`` explicitly bound to ``target_slug``."""
    from . import tracking

    if not isinstance(rec, tracking.WorktreeRecord):
        return None
    norm_slug = target_slug.strip().casefold()
    if pr_number is not None:
        for pr in rec.prs:
            if (
                pr.number == pr_number
                and pr.repo.strip().casefold() == norm_slug
                and core._pr_matches_host(pr, target_host)
            ):
                return pr
        return None
    if include_branch_pr and head_branch:
        clean_head = head_branch.split(":", 1)[-1].strip()
        for pr in rec.prs:
            if (
                pr.branch == clean_head
                and pr.repo.strip().casefold() == norm_slug
                and core._pr_matches_host(pr, target_host)
                and not (
                    bool(pr.closed_at)
                    or pr.provider_confirmed_terminal
                    or str(pr.state or "").strip().lower() in {"closed", "merged"}
                )
            ):
                return pr
    return None


def supplied_marker_allowed_for_destination(
    marker: str,
    target_repo_slug: str,
    *,
    target_host: str = "",
    active_cfg: cfg.Config | None,
    matched_pr: object,
    source_rec: object = None,
    source_proj: str | None = None,
    visibility: str | None,
    require_encrypted_codename: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, bool]:
    from . import tracking
    from .providers import attribution as attr

    pr_obj = matched_pr if isinstance(matched_pr, tracking.PRRecord) else None
    rec_obj = source_rec if isinstance(source_rec, tracking.WorktreeRecord) else None
    effective_mode, frozen_explicit = core._resolve_target_policy(
        target_repo_slug,
        active_cfg,
        pr_obj,
        target_host=target_host,
        source_rec=rec_obj,
    )
    if effective_mode is False:
        return True, False
    if frozen_explicit is None and rec_obj is not None:
        src_cfg = core._load_project_cfg(source_proj, active_cfg)
        if src_cfg is not None and src_cfg.default_repo.pr.source_attribution is False:
            return True, False
    fields = attr.parse_marker(marker) or {}
    if "worktree" in fields:
        return False, core._target_allows_raw_internal(
            target_repo_slug,
            effective_mode,
            visibility,
            target_host=target_host,
            active_cfg=active_cfg,
        )
    if "codename" not in fields:
        return False, False
    if require_encrypted_codename and is_strict_encrypted_required(environ):
        return False, bool(fields.get("enc"))
    return False, True


def sanitize_unattributed_body_impl(
    body: str,
    target_repo_slug: str,
    *,
    pr_number: int | None = None,
    head_branch: str | None = None,
    target_host: str = "",
    cwd: Path | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    from .providers.attribution_body import strip_unquoted_source_comments

    if not core.auto_attribution_enabled(environ=environ):
        return body
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    source_rec, source_proj, _, _, matched_pr = core.resolve_source_and_agent_records(
        target_repo_slug,
        pr_number=pr_number,
        head_branch=head_branch,
        target_host=target_host,
        cwd=cwd,
        config=active_cfg,
    )
    existing, has_nonliteral = core._inspect_source_comments(body)
    if existing is not None:
        anon, permitted = supplied_marker_allowed_for_destination(
            existing,
            target_repo_slug,
            target_host=target_host,
            active_cfg=active_cfg,
            matched_pr=matched_pr,
            source_rec=source_rec,
            source_proj=source_proj,
            visibility=visibility,
        )
        if anon:
            return strip_unquoted_source_comments(body).rstrip(" \t\r\n")
        if permitted:
            return body
    return strip_unquoted_source_comments(body).rstrip(" \t\r\n") if has_nonliteral else body


def sync_reused_pr_metadata_impl(
    config: cfg.Config,
    result: dict[str, object],
    *,
    args: object = None,
    repo: str | None = None,
    title: str | None = None,
    body: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    if not core.auto_attribution_enabled():
        return
    if args is not None and (getattr(args, "dry_run", False) or getattr(args, "no_open", False)):
        return
    if result.get("pr_open_skipped"):
        return
    num = result.get("number")
    clean_title = title.strip() if title and title.strip() else None
    if not isinstance(num, int) or (body is None and clean_title is None):
        return
    slug = str(repo or result.get("repo") or config.default_repo.pr.repository or "").strip()
    if not slug:
        return
    attr_override = (
        False if (args is not None and getattr(args, "no_attribution", False)) else None
    )
    from . import pr_metadata

    try:
        meta_res = (
            pr_metadata.update_metadata(
                config, slug, num, title=clean_title, body=body, attribution=attr_override
            )
            if attr_override is not None
            else pr_metadata.update_metadata(config, slug, num, title=clean_title, body=body)
        )
    except Exception as exc:
        meta_res = {"ok": False, "error": str(exc) or type(exc).__name__}
    result["metadata_update"] = meta_res
    if (
        warn is not None
        and not getattr(args, "json", False)
        and not meta_res.get("ok")
        and meta_res.get("error")
    ):
        warn(f"Existing PR metadata update did not confirm: {meta_res['error']}")


def prepare_native_metadata_current_and_fallback(
    raw_current: str,
    requested: str,
    target_repo_slug: str,
    pr_number: int,
    *,
    provider_name: str,
    raw_host: str,
    fallback_marker: str | Callable[[], str | None] | None = "",
    attribution_override: bool | None = None,
    config: cfg.Config | None = None,
    visibility: str | None = None,
) -> tuple[str, str | Callable[[], str | None] | None]:
    """Sanitize ``raw_current`` against destination/PR policy for native metadata updates."""
    if not core.auto_attribution_enabled():
        return raw_current, fallback_marker
    host = core._canonicalize_authority(raw_host, provider_name=provider_name)
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    source_rec, source_proj, _, _, matched_pr = core.resolve_source_and_agent_records(
        target_repo_slug, pr_number=pr_number, target_host=host, config=active_cfg
    )
    _, req_has_source = core._inspect_source_comments(requested)
    has_policy_binding = (
        config is not None
        or fallback_marker != ""
        or attribution_override is not None
        or matched_pr is not None
        or core._project_for_slug(target_repo_slug, active_cfg, target_host=host) is not None
        or provider_name.strip().casefold() == "github"
        or visibility is not None
        or req_has_source
    )
    if not has_policy_binding:
        return raw_current, fallback_marker
    sanitized = core.sanitize_unattributed_body(
        raw_current,
        target_repo_slug,
        pr_number=pr_number,
        target_host=host,
        config=active_cfg,
        visibility=visibility,
    )
    if attribution_override is False:
        from .providers.attribution_body import strip_unquoted_source_comments

        return strip_unquoted_source_comments(sanitized).rstrip(" \t\r\n"), None
    eff_mode, frozen_explicit = core._resolve_target_policy(
        target_repo_slug,
        active_cfg,
        matched_pr,
        target_host=host,
        source_rec=source_rec,
    )
    if eff_mode is False:
        return sanitized, None
    if frozen_explicit is None and source_rec is not None:
        src_cfg = core._load_project_cfg(source_proj, active_cfg)
        if src_cfg is not None and src_cfg.default_repo.pr.source_attribution is False:
            return sanitized, None
    return sanitized, fallback_marker


def resolve_operation_endpoint_scope(
    target_repo_slug: str, active_cfg: cfg.Config | None
) -> tuple[str, str]:
    """Return ``(provider_name, endpoint_host)`` for scoping operation attribution cache."""
    target_prcfg: cfg.PRConfig | None = None
    if active_cfg is not None:
        try:
            res = pr_config.resolve_repo_config_for_slug(active_cfg, target_repo_slug)
            if res.resolved and res.repo_config is not None:
                target_prcfg = res.repo_config.pr
        except Exception:
            target_prcfg = None
        if target_prcfg is None:
            target_prcfg = active_cfg.default_repo.pr
    if target_prcfg is None:
        target_proj = core._project_for_slug(target_repo_slug, active_cfg)
        target_cfg = core._load_project_cfg(target_proj)
        if target_cfg is not None:
            target_prcfg = target_cfg.default_repo.pr
    raw_prov = (target_prcfg.provider if target_prcfg else "") or "github"
    provider_name = raw_prov.strip().casefold()
    api_base = ((target_prcfg.api_base if target_prcfg else "") or "").strip()
    try:
        from . import providers

        authority = providers.get_provider(provider_name).authority_endpoint(api_base)
    except Exception:
        authority = api_base
    host = (
        core._canonicalize_authority(authority, provider_name=provider_name)
        if authority
        else ("github.com" if provider_name == "github" else "")
    )
    return provider_name, host


def _read_operation_cache(
    cache_file: Path, input_hash: str, expected_scope: str
) -> tuple[bool, str | None]:
    try:
        raw = cache_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        cached = json.loads(raw)
    except ValueError:
        return True, None
    if isinstance(cached, dict):
        if cached.get("scope") != expected_scope:
            return False, None
        if cached.get("input_sha256") == input_hash and isinstance(
            cached.get("stamped_body"), str
        ):
            return True, str(cached["stamped_body"])
        return True, None
    return True, None


def _atomic_retain_operation_cache(
    cache_dir: Path,
    cache_file: Path,
    payload_bytes: bytes,
    input_hash: str,
    expected_scope: str,
    candidate: str,
) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_raw = tempfile.mkstemp(dir=cache_dir, prefix=f".{cache_file.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload_bytes)
            handle.flush()
        try:
            os.link(tmp_path, cache_file)
        except FileExistsError:
            _, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
            if winner is not None:
                return winner
            raise ValueError(
                "Operation attribution cache already binds --operation-id to another payload"
            ) from None
        except OSError:
            lock_path = cache_dir / f"{cache_file.stem}.lock"
            deadline = time.monotonic() + 2.0
            lock_fd: int | None = None
            while time.monotonic() < deadline:
                try:
                    lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    break
                except FileExistsError:
                    time.sleep(0.01)
            if lock_fd is None:
                _, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
                if winner is not None:
                    return winner
                raise ValueError(
                    "Timed out acquiring operation attribution cache lock before dispatch"
                ) from None
            try:
                os.close(lock_fd)
                exists, winner = _read_operation_cache(cache_file, input_hash, expected_scope)
                if winner is not None:
                    return winner
                if exists:
                    raise ValueError(
                        "Operation attribution cache conflict for --operation-id"
                    ) from None
                os.replace(tmp_path, cache_file)
            finally:
                lock_path.unlink(missing_ok=True)
        _, verified = _read_operation_cache(cache_file, input_hash, expected_scope)
        if verified is None:
            raise ValueError(
                "Failed to verify persisted operation attribution payload before dispatch"
            )
        return verified
    finally:
        tmp_path.unlink(missing_ok=True)


def _load_consumed_ledger_row(
    kind: str, operation_id: str, state_dir: Path | None
) -> dict[str, object] | None:
    from . import pr_ado_remediation
    from .registry_paths import registry_path

    if not operation_id:
        return None
    op_digest = pr_ado_remediation.digest(operation_id)
    if kind in ("comment", "review"):
        target = f"feedback-op-{op_digest}"
        key = f"feedback:{op_digest}"
    elif kind == "close":
        target = f"close-op-{op_digest}"
        key = f"close:{op_digest}"
    else:
        return None
    root = state_dir if state_dir is not None else registry_path("pr-remediation")
    ledger_file = Path(root) / f"{target}.json"
    if not ledger_file.is_file():
        return None
    try:
        with pr_ado_remediation.Ledger(target, state_dir=state_dir).locked() as ledger:
            row = ledger.records.get(key)
            return dict(row) if isinstance(row, dict) else None
    except Exception:
        return None


def _prior_matches_payload(
    prior: dict[str, object],
    *,
    kind: str,
    head_sha: str,
    event: str,
    payload: str,
    provider_name: str = "",
    endpoint_host: str = "",
    repo_slug: str = "",
    pr_number: int | None = None,
) -> bool:
    from . import pr_ado_remediation

    req_hash = prior.get("request_hash")
    target = prior.get("target")
    actor = prior.get("actor")
    norm_head = head_sha.strip().lower()
    events = (
        [event.strip().upper()]
        if event.strip()
        else (["COMMENTED", "APPROVED", "CHANGES_REQUESTED"] if kind == "review" else [""])
    )
    if isinstance(req_hash, str) and isinstance(target, str) and target:
        prov = target.partition("-")[0]
        if kind in ("comment", "review") and isinstance(actor, str):
            for ev in events:
                cand = pr_ado_remediation.digest(
                    [prov, target, actor, kind, norm_head, ev, payload]
                )
                if cand == req_hash:
                    return True
        elif kind == "close":
            cand = pr_ado_remediation.digest([prov, target, actor, norm_head, payload])
            if cand == req_hash:
                return True
    caller_hash = prior.get("caller_hash")
    if isinstance(caller_hash, str) and provider_name and repo_slug and pr_number is not None:
        if kind in ("comment", "review"):
            for ev in events:
                cand_c = pr_ado_remediation.digest(
                    [
                        provider_name,
                        endpoint_host,
                        repo_slug.strip().casefold(),
                        pr_number,
                        kind,
                        norm_head,
                        ev,
                        payload,
                    ]
                )
                if cand_c == caller_hash:
                    return True
        elif kind == "close":
            cand_c = pr_ado_remediation.digest(
                [
                    provider_name,
                    endpoint_host,
                    repo_slug.strip().casefold(),
                    pr_number,
                    norm_head,
                    payload,
                ]
            )
            if cand_c == caller_hash:
                return True
    return False


def stamp_body_for_operation(
    body: str,
    target_repo_slug: str,
    *,
    kind: str,
    operation_id: str,
    pr_number: int | None = None,
    head_sha: str = "",
    event: str = "",
    config: cfg.Config | None = None,
    state_dir: Path | None = None,
) -> str:
    """Stamp ``body`` idempotently per ``operation_id`` scoped to provider and endpoint."""
    active_cfg = config
    if active_cfg is None:
        try:
            active_cfg = cfg.load_config()
        except Exception:
            active_cfg = None
    provider_name, endpoint_host = resolve_operation_endpoint_scope(target_repo_slug, active_cfg)
    op_scope = f"{provider_name}:{endpoint_host}"
    canon_event = event.strip().upper() if kind == "review" else ""
    input_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    cache_key = hashlib.sha256(
        (
            f"{op_scope}\0{target_repo_slug.casefold()}\0{pr_number}\0"
            f"{head_sha.strip().lower()}\0{kind}\0{canon_event}\0{operation_id}\0{input_hash}"
        ).encode()
    ).hexdigest()
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        cache_dir = Path(durable).expanduser() / "state" / "operation-attribution"
    else:
        agent_home = os.environ.get("AGENT_HOME", "").strip()
        base = Path(agent_home).expanduser() if agent_home else Path.home()
        cache_dir = base / ".copilot-extensions" / "state" / "operation-attribution"
    cache_file = cache_dir / f"{cache_key}.json"
    exists, hit = _read_operation_cache(cache_file, input_hash, op_scope)

    prior = _load_consumed_ledger_row(kind, operation_id, state_dir)
    if prior is not None:
        if _prior_matches_payload(
            prior,
            kind=kind,
            head_sha=head_sha,
            event=event,
            payload=body,
            provider_name=provider_name,
            endpoint_host=endpoint_host,
            repo_slug=target_repo_slug,
            pr_number=pr_number,
        ):
            return body
        if hit is not None and _prior_matches_payload(
            prior,
            kind=kind,
            head_sha=head_sha,
            event=event,
            payload=hit,
            provider_name=provider_name,
            endpoint_host=endpoint_host,
            repo_slug=target_repo_slug,
            pr_number=pr_number,
        ):
            return hit
        try:
            recomputed = core.stamp_body(
                body,
                target_repo_slug,
                pr_number=pr_number,
                head_sha=head_sha,
                target_host=endpoint_host,
                config=active_cfg,
                environ={**os.environ, "CE_KILLSWITCH": ""},
            )
            if _prior_matches_payload(
                prior,
                kind=kind,
                head_sha=head_sha,
                event=event,
                payload=recomputed,
                provider_name=provider_name,
                endpoint_host=endpoint_host,
                repo_slug=target_repo_slug,
                pr_number=pr_number,
            ):
                return recomputed
        except Exception:
            pass
        return body

    if not core.auto_attribution_enabled():
        return body
    if hit is not None:
        revalidated = core.stamp_body(
            hit,
            target_repo_slug,
            pr_number=pr_number,
            head_sha=head_sha,
            target_host=endpoint_host,
            config=active_cfg,
        )
        if revalidated != hit:
            raise ValueError(
                "Cached unconsumed operation payload no longer satisfies current "
                "attribution policy; retry with a new --operation-id"
            )
        return hit
    if exists:
        raise ValueError(
            "Operation attribution cache conflict or unreadable state for --operation-id; "
            "refusing dispatch"
        )

    stamped = core.stamp_body(
        body,
        target_repo_slug,
        pr_number=pr_number,
        head_sha=head_sha,
        target_host=endpoint_host,
        config=active_cfg,
    )
    payload_bytes = json.dumps(
        {"scope": op_scope, "input_sha256": input_hash, "stamped_body": stamped},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        return _atomic_retain_operation_cache(
            cache_dir, cache_file, payload_bytes, input_hash, op_scope, stamped
        )
    except OSError as exc:
        raise ValueError(
            f"Failed to persist operation attribution payload before dispatch: {exc}"
        ) from exc
