"""High-performance multi-signal PR ownership collection and correlation.

Supplements held PR claims with additive, explicitly tiered attribution
signals:
1. Tier 0 -- Instant local AES-GCM decryption of ``enc=`` source markers
   (identifies offline/external machines with zero SSH and zero extra API calls).
2. Local-only Git checkout signals (physical worktree HEADs, local
   ``refs/heads/*`` and ``refs/agent-worktrees/*`` -- explicitly excluding
   ``refs/remotes/*`` and monitor/scan refs that mirror fetched upstream PRs --
   plus optional squash-invariant ``git patch-id --stable`` matching).
3. Exact suffixed codename / root-codename matching (and bare codename
   corroborated by a matching ``-<4hex>`` PR branch suffix).
4. Session binding matches (commit ``Copilot-Session`` trailers against
   recorded worktree sessions).
5. Explicit separation of bare two-word codename matches into low-confidence
   ``ambiguous_matches`` so cross-machine/historical collisions are never
   presented as ownership proofs.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from . import codename_attribution, config as cfg, git_ops, identity_marker, pr_patch_ids, repos
from .providers import attribution as attr

_BRANCH_HEX_RE = re.compile(r"-([0-9a-f]{4})\Z")
_COPILOT_SESSION_RE = re.compile(r"(?im)^Copilot-Session:\s*([0-9a-f-]{36})\s*$")
_UNRESOLVED_KEY = object()


def parse_source_attribution(body: str | None) -> dict[str, Any] | None:
    """Parse the public-safe source-attribution marker from a PR body."""
    if not isinstance(body, str) or not body:
        return None
    fields = attr.parse_marker(body)
    if not fields:
        return None
    result: dict[str, Any] = {}
    if "workflow" in fields:
        result["workflow"] = fields["workflow"]
        if "run" in fields:
            result["run"] = fields["run"]
        return result
    if "codename" in fields:
        result["codename"] = fields["codename"]
        if "root" in fields:
            result["root"] = fields["root"]
        enc = fields.get("enc")
        result["has_enc"] = bool(enc)
        if enc:
            result["enc"] = enc
        return result
    if "worktree" in fields:
        for key in ("worktree", "machine", "session", "head"):
            if key in fields:
                result[key] = fields[key]
        return result
    return None


def load_sweep_identity_key() -> bytes | None:
    """Resolve the shared identity key at most once per sweep invocation."""
    return identity_marker.load_identity_key()


def decode_pr_attribution(
    source_attribution: dict[str, Any] | None,
    *,
    identity_key: bytes | None | object = _UNRESOLVED_KEY,
) -> dict[str, Any] | None:
    """Best-effort local Tier-0 decryption of an ``enc=`` marker (0 network)."""
    if not isinstance(source_attribution, dict):
        return None
    enc = source_attribution.get("enc")
    if not isinstance(enc, str) or not enc:
        return None
    if identity_key is _UNRESOLVED_KEY:
        resolved_key = load_sweep_identity_key()
    else:
        resolved_key = identity_key if isinstance(identity_key, bytes) else None
    if resolved_key is None:
        return {"status": "unavailable", "error": "shared identity key unavailable"}
    try:
        payload = identity_marker.decrypt_identity_payload(enc, key=resolved_key)
        return {"status": "decoded", "payload": payload}
    except identity_marker.IdentityMarkerError as exc:
        return {"status": "unavailable", "error": str(exc)}


def _is_git_repo_dir(path: Path) -> bool:
    """True for ordinary checkouts, converted clones, and direct bare anchors."""
    if (path / ".git").exists():
        return True
    return (path / "HEAD").is_file() and (path / "objects").is_dir()


def _git_dir_args(anchor: Path) -> tuple[str, ...]:
    """Explicit ``--git-dir`` for direct bare anchors (required under safe.bareRepository=explicit)."""
    if not (anchor / ".git").exists() and (anchor / "HEAD").is_file():
        return ("--git-dir", str(anchor))
    return ()


def _batch_existing_commits(anchor: Path, shas: set[str]) -> set[str]:
    """Check existence of all candidate commit SHAs in ONE isolated git cat-file call."""
    if not shas:
        return set()
    from agent_procutil import no_window_kwargs
    import subprocess

    proc = subprocess.run(
        ["git", *_git_dir_args(anchor), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input="\n".join(sorted(shas)) + "\n",
        cwd=str(anchor),
        env=git_ops.repository_identity_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        **no_window_kwargs(),
    )
    if proc.returncode != 0:
        return set()
    present: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "commit":
            present.add(parts[0])
    return present


def _resolve_base_ref(anchor: Path, branch_name: str) -> str:
    """Resolve ``origin/<branch_name>`` or local ``<branch_name>`` (or ``""``)."""
    gd = _git_dir_args(anchor)
    for candidate in (f"origin/{branch_name}", branch_name):
        chk = git_ops.git(
            *gd, "rev-parse", "--verify", candidate,
            cwd=str(anchor), check=False, timeout=5, isolated_repository=True,
        )
        if chk.returncode == 0:
            return candidate
    return ""


def _patch_id_for_anchor(anchor: Path, base: str, head: str) -> str:
    gd = _git_dir_args(anchor)
    if not gd:
        return pr_patch_ids._patch_id(base, head, cwd=str(anchor))
    from agent_procutil import no_window_kwargs
    import subprocess

    diff = git_ops.git(
        *gd, "diff", f"{base}..{head}",
        cwd=str(anchor), check=False, timeout=30, isolated_repository=True,
    )
    if diff.returncode != 0 or not diff.stdout:
        return ""
    pid = subprocess.run(
        ["git", "patch-id", "--stable"],
        input=diff.stdout,
        cwd=str(anchor),
        env=git_ops.repository_identity_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **no_window_kwargs(),
    )
    if pid.returncode != 0 or not pid.stdout.strip():
        return ""
    return str(pid.stdout.strip().split()[0])


def enrich_pr_rows_from_local_git(
    repo_slug: str,
    rows: list[dict[str, Any]],
    *,
    match_patch_id: bool = False,
    has_root_sessions: bool = True,
    authority: str | None = None,
) -> list[dict[str, Any]]:
    """Populate PR-side ``commit_sessions`` and optional ``patch_id`` from local git objects.

    Uses batched object existence checks and skips work that cannot contribute
    evidence (zero subprocesses when no root carries sessions and
    ``match_patch_id`` is False). Never scans shared ancestry when a merge-base
    cannot be resolved or equals the PR head.
    """
    if not rows or (not has_root_sessions and not match_patch_id):
        return list(rows)
    resolved = _find_local_anchor_for_slug(repo_slug, authority=authority)
    if resolved is None:
        return list(rows)
    anchor, default_branch, _ = resolved
    anchor_str = str(anchor)
    gd = _git_dir_args(anchor)

    candidate_shas: set[str] = set()
    for row in rows:
        head_sha = str(row.get("head_sha") or "")
        if not head_sha:
            continue
        need_sessions = has_root_sessions and "commit_sessions" not in row
        need_patch = match_patch_id and not row.get("patch_id")
        if not need_sessions and not need_patch:
            continue
        candidate_shas.add(head_sha)
        base_sha = str(row.get("base_sha") or "")
        if base_sha:
            candidate_shas.add(base_sha)

    if not candidate_shas:
        return list(rows)

    existing_commits = _batch_existing_commits(anchor, candidate_shas)
    if not existing_commits:
        return list(rows)

    resolved_base_refs: dict[str, str] = {}

    def _base_ref_for(name: str) -> str:
        if name not in resolved_base_refs:
            resolved_base_refs[name] = _resolve_base_ref(anchor, name)
        return resolved_base_refs[name]

    enriched: list[dict[str, Any]] = []
    for row in rows:
        head_sha = str(row.get("head_sha") or "")
        if not head_sha or head_sha not in existing_commits:
            enriched.append(row)
            continue
        need_sessions = has_root_sessions and "commit_sessions" not in row
        need_patch = match_patch_id and not row.get("patch_id")
        if not need_sessions and not need_patch:
            enriched.append(row)
            continue

        base_commit = ""
        base_sha = str(row.get("base_sha") or "")
        if base_sha and base_sha in existing_commits:
            mb = git_ops.git(
                *gd, "merge-base", base_sha, head_sha,
                cwd=anchor_str, check=False, timeout=10, isolated_repository=True,
            )
            if mb.returncode == 0 and mb.stdout.strip():
                base_commit = mb.stdout.strip()
        if not base_commit:
            explicit_base_ref = str(row.get("base_ref") or "")
            # When an explicit base_ref is named on the PR, never silently fall
            # back to the default branch if that target ref is absent locally.
            if explicit_base_ref:
                ref_target = _base_ref_for(explicit_base_ref)
            else:
                ref_target = _base_ref_for(default_branch)
            if ref_target:
                mb = git_ops.git(
                    *gd, "merge-base", ref_target, head_sha,
                    cwd=anchor_str, check=False, timeout=10, isolated_repository=True,
                )
                if mb.returncode == 0 and mb.stdout.strip():
                    base_commit = mb.stdout.strip()

        # Never scan shared ancestry when merge-base is unavailable or equals head.
        if not base_commit or base_commit == head_sha:
            enriched.append(row)
            continue

        updates: dict[str, Any] = {}
        if need_sessions:
            log_proc = git_ops.git(
                *gd, "log", "-n", "50", "--format=%B", f"{base_commit}..{head_sha}",
                cwd=anchor_str, check=False, timeout=10, isolated_repository=True,
            )
            if log_proc.returncode == 0 and log_proc.stdout:
                found_sessions = sorted(set(_COPILOT_SESSION_RE.findall(log_proc.stdout)))
                if found_sessions:
                    updates["commit_sessions"] = found_sessions
        if need_patch:
            pid = _patch_id_for_anchor(anchor, base_commit, head_sha)
            if pid:
                updates["patch_id"] = pid
        enriched.append({**row, **updates} if updates else row)
    return enriched


def _remote_authority(remote_url: str) -> str | None:
    """Extract canonical forge host/authority from a Git remote URL."""
    from urllib.parse import urlsplit
    from .claims_find_cli import canonical_authority

    url = (remote_url or "").strip()
    if "://" in url:
        parsed = urlsplit(url)
        try:
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return None
        if not host:
            return None
        scheme = (parsed.scheme or "").lower()
        if scheme == "ssh":
            if host == "ssh.github.com" and port == 443:
                return "github.com"
            if port == 22:
                port = None
        host_part = f"[{host}]" if ":" in host else host
        netloc = f"{host_part}:{port}" if port is not None else host_part
        return canonical_authority(f"{scheme}://{netloc}")
    head, sep, _ = url.partition(":")
    if sep and len(head) > 1 and "/" not in head and "\\" not in head:
        host = head.rpartition("@")[2].lower()
        return canonical_authority(host) if host else None
    return None


def _find_local_anchor_for_slug(
    repo_slug: str, *, authority: str | None = None,
) -> tuple[Path, str, str | None] | None:
    """Resolve a registered local anchor checkout matching *repo_slug* and optional *authority*."""
    target = repo_slug.lower()
    expected_auth = authority.lower() if authority else None
    try:
        entries = repos.list_repos()
    except Exception:
        return None
    for entry in entries:
        if not entry.remote:
            continue
        slug = git_ops.slug_from_url(entry.remote)
        if not slug or slug.lower() != target:
            continue
        entry_auth = _remote_authority(entry.remote)
        if expected_auth and (not entry_auth or entry_auth.lower() != expected_auth):
            continue
        try:
            anchor = repos.registered_entry_root(entry)
        except Exception:
            continue
        if _is_git_repo_dir(anchor):
            return anchor, entry.default_branch or "main", entry_auth
    return None


def collect_local_git_signals(
    repo_slug: str,
    config: cfg.Config,
    *,
    match_patch_id: bool = False,
    base_refs: tuple[str, ...] = (),
    authority: str | None = None,
) -> dict[str, Any] | None:
    """Collect local-only Git worktree and ref ownership signals for *repo_slug*.

    Explicitly inspects ONLY physical worktrees, ``refs/heads/``, and
    ``refs/agent-worktrees/`` -- never ``refs/remotes/*`` -- so fetched
    upstream PR branches on other machines never false-positive as local
    ownership.
    """
    resolved = _find_local_anchor_for_slug(repo_slug, authority=authority)
    if resolved is None:
        return None
    anchor, default_branch, observed_authority = resolved
    anchor_str = str(anchor)
    gd = _git_dir_args(anchor)
    is_bare_anchor = bool(gd)

    wt_proc = git_ops.git(
        *gd, "worktree", "list", "--porcelain",
        cwd=anchor_str, check=False, timeout=15, isolated_repository=True,
    )
    if wt_proc.returncode != 0:
        raise RuntimeError(f"git worktree list failed with exit {wt_proc.returncode}")
    worktrees: list[dict[str, Any]] = []
    raw_wts: list[dict[str, str]] = []
    if wt_proc.stdout:
        current: dict[str, str] = {}
        for line in wt_proc.stdout.splitlines():
            if not line.strip():
                if current:
                    raw_wts.append(current)
                    current = {}
            else:
                key, _, value = line.partition(" ")
                current[key] = value
        if current:
            raw_wts.append(current)

        target_bases: list[tuple[str, str]] = []
        if match_patch_id:
            requested = tuple(dict.fromkeys([default_branch, *(r for r in base_refs if r)]))
            for bname in requested:
                ref_target = _resolve_base_ref(anchor, bname)
                if ref_target:
                    target_bases.append((bname, ref_target))

        anchor_resolved = anchor.resolve()
        for item in raw_wts:
            wt_path = item.get("worktree", "")
            head = item.get("HEAD", "")
            branch = item.get("branch", "").removeprefix("refs/heads/")
            entry: dict[str, Any] = {"path": wt_path, "head": head, "branch": branch}
            if match_patch_id and wt_path and head and target_bases:
                try:
                    is_anchor = Path(wt_path).resolve() == anchor_resolved
                except OSError:
                    is_anchor = wt_path == anchor_str
                if not is_anchor:
                    patch_by_base: dict[str, str] = {}
                    for bname, ref_target in target_bases:
                        mb = git_ops.git(
                            *gd, "merge-base", ref_target, head,
                            cwd=anchor_str, check=False, timeout=10, isolated_repository=True,
                        )
                        base_sha = mb.stdout.strip() if mb.returncode == 0 else ""
                        if base_sha and base_sha != head:
                            pid = _patch_id_for_anchor(anchor, base_sha, head)
                            if pid:
                                patch_by_base[bname] = pid
                    if default_branch in patch_by_base:
                        entry["patch_id"] = patch_by_base[default_branch]
                    elif patch_by_base:
                        entry["patch_id"] = next(iter(patch_by_base.values()))
                    if patch_by_base:
                        entry["patch_ids"] = patch_by_base
            worktrees.append(entry)

    is_bare_anchor = bool(gd) or any("bare" in item for item in raw_wts)

    # For a bare anchor (either direct bare or `<anchor>/.git`), `refs/heads/*`
    # mirrors upstream branches (e.g. `refs/heads/pr/*` from other machines).
    # Restrict bare-anchor ref evidence strictly to locally owned
    # `refs/heads/worktree/*` and `refs/agent-worktrees/*`.
    ref_namespaces = (
        ("refs/heads/worktree", "refs/agent-worktrees")
        if is_bare_anchor else ("refs/heads", "refs/agent-worktrees")
    )
    ref_proc = git_ops.git(
        *gd, "for-each-ref", "--format=%(objectname) %(refname)",
        *ref_namespaces,
        cwd=anchor_str, check=False, timeout=15, isolated_repository=True,
    )
    if ref_proc.returncode != 0:
        raise RuntimeError(f"git for-each-ref failed with exit {ref_proc.returncode}")
    local_refs: list[dict[str, str]] = []
    if ref_proc.stdout:
        for line in ref_proc.stdout.splitlines():
            sha, sep, ref = line.partition(" ")
            if sep and sha and ref:
                local_refs.append({"sha": sha, "ref": ref})

    return {
        "anchor": anchor_str,
        "authority": observed_authority,
        "worktrees": worktrees,
        "local_refs": local_refs,
    }


def validate_git_signals(value: object) -> None:
    """Validate optional ``git_signals`` emitted by a cell observation."""
    if value is None:
        return
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("anchor"), str)
        or not isinstance(value.get("worktrees"), list)
        or not isinstance(value.get("local_refs"), list)
    ):
        raise ValueError("The selected cell returned invalid git_signals data")
    if "authority" in value and value["authority"] is not None:
        from .claims_find_cli import canonical_authority

        auth = value["authority"]
        if (
            not isinstance(auth, str)
            or not auth
            or auth != auth.strip()
            or "://" in auth
            or canonical_authority(auth) is None
        ):
            raise ValueError("The selected cell returned invalid git_signals authority data")
    for wt in value["worktrees"]:
        if (
            not isinstance(wt, dict)
            or any(not isinstance(wt.get(k), str) for k in ("path", "head", "branch"))
            or ("patch_id" in wt and not isinstance(wt["patch_id"], str))
            or (
                "patch_ids" in wt
                and (
                    not isinstance(wt["patch_ids"], dict)
                    or any(
                        not isinstance(k, str) or not isinstance(v, str)
                        for k, v in wt["patch_ids"].items()
                    )
                )
            )
        ):
            raise ValueError("The selected cell returned invalid git worktree signal data")
    for ref in value["local_refs"]:
        if (
            not isinstance(ref, dict)
            or any(not isinstance(ref.get(k), str) for k in ("sha", "ref"))
            or not ref["ref"].startswith(("refs/heads/", "refs/agent-worktrees/"))
        ):
            raise ValueError("The selected cell returned invalid local git ref signal data")


def _matches_suffixed_handle(handle: str, worktree_id: str, codename: str) -> bool:
    split = codename_attribution.split_codename_selector(handle)
    if split is None:
        return False
    bare, suffix = split
    short = codename_attribution.worktree_short_id(worktree_id)
    if worktree_id == handle:
        return True
    return bool(codename and codename == bare and short == suffix)


def correlate_pr_signals(
    pr_row: dict[str, Any],
    cells: list[dict[str, Any]],
    *,
    identity_key: bytes | None | object = _UNRESOLVED_KEY,
    authority: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Correlate one open PR against Tier-0 decrypted identity and all cell signals.

    Returns ``(signals, ambiguous_matches, decrypted_owner)``.
    """
    from .claims_find_cli import canonical_authority

    signals: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    decrypted_owner: dict[str, Any] | None = None
    expected_authority = (
        canonical_authority(authority)
        if isinstance(authority, str) and authority.strip()
        else None
    )

    raw_source = pr_row.get("source_attribution")
    source_attr: dict[str, Any] = raw_source if isinstance(raw_source, dict) else {}
    head_sha = str(pr_row.get("head_sha") or "")
    head_ref = str(pr_row.get("head_ref") or "")
    pr_patch_id = str(pr_row.get("patch_id") or "")
    commit_sessions = set(pr_row.get("commit_sessions") or ())

    # 1. Workflow automation origin
    if source_attr.get("workflow"):
        sig: dict[str, Any] = {
            "evidence": "workflow-automation",
            "workflow": source_attr["workflow"],
        }
        if source_attr.get("run"):
            sig["run"] = source_attr["run"]
        signals.append(sig)

    # 2. Raw internal attribution marker (private repos with source_attribution: true)
    if source_attr.get("worktree"):
        signals.append({
            "evidence": "raw-source-marker",
            "worktree_id": source_attr["worktree"],
            "machine": source_attr.get("machine", ""),
            "session": source_attr.get("session", ""),
        })

    # 3. Tier-0 instant local decryption of enc= (identifies offline/external machines!)
    decoded = decode_pr_attribution(source_attr, identity_key=identity_key)
    if decoded and decoded["status"] == "decoded":
        payload = decoded["payload"]
        decrypted_owner = payload
        signals.append({
            "evidence": "decrypted-identity",
            "machine": payload.get("machine", ""),
            "project": payload.get("project", ""),
            "worktree_id": payload.get("worktree_id", ""),
            "session": payload.get("session", ""),
            "origin": payload.get("origin"),
        })

    codename = str(source_attr.get("codename") or "")
    root_codename = str(source_attr.get("root") or "")
    branch_hex_match = _BRANCH_HEX_RE.search(head_ref) if head_ref else None
    branch_hex = branch_hex_match.group(1) if branch_hex_match else ""

    for cell in cells:
        obs = cell.get("observation")
        if not isinstance(obs, dict):
            continue
        cell_name = cell.get("cell", "")

        # 4. Local-only Git worktree and ref signals (require matching forge authority
        # AND commit/content match -- never attribute across hosts or solely by branch name).
        git_sig = obs.get("git_signals")
        git_auth_raw = git_sig.get("authority") if isinstance(git_sig, dict) else None
        git_auth = (
            git_auth_raw.strip().lower()
            if isinstance(git_auth_raw, str) and git_auth_raw.strip() and "://" not in git_auth_raw
            else None
        )
        if isinstance(git_sig, dict) and expected_authority and git_auth == expected_authority.lower():
            for wt in git_sig.get("worktrees", ()):
                reasons: list[str] = []
                if head_sha and wt.get("head") == head_sha:
                    reasons.append("head-sha")
                wt_patch_ids: set[str] = set()
                if isinstance(wt.get("patch_id"), str) and wt["patch_id"]:
                    wt_patch_ids.add(wt["patch_id"])
                if isinstance(wt.get("patch_ids"), dict):
                    wt_patch_ids.update(
                        v for v in wt["patch_ids"].values() if isinstance(v, str) and v
                    )
                if pr_patch_id and pr_patch_id in wt_patch_ids:
                    reasons.append("patch-id")
                if reasons:
                    if head_ref and wt.get("branch") == head_ref:
                        reasons.append("branch")
                    signals.append({
                        "evidence": "local-git-worktree",
                        "cell": cell_name,
                        "path": wt["path"],
                        "branch": wt["branch"],
                        "head": wt["head"],
                        "matched_by": reasons,
                    })
            for ref in git_sig.get("local_refs", ()):
                rname = ref.get("ref", "")
                if head_sha and ref.get("sha") == head_sha:
                    signals.append({
                        "evidence": "local-git-ref",
                        "cell": cell_name,
                        "ref": rname,
                        "sha": ref["sha"],
                    })

        # 5. Worktree root codename, suffixed-handle, and session correlation
        for root in obs.get("roots", ()):
            if not isinstance(root, dict):
                continue
            wid = root.get("worktree_id") or ""
            cn = root.get("codename") or ""
            proj = root.get("project") or ""
            status = root.get("status") or ""
            raw_ownership = root.get("ownership")
            ownership: dict[str, Any] = raw_ownership if isinstance(raw_ownership, dict) else {}
            root_sessions = {
                s for s in (
                    ownership.get("bound_session_id"),
                    ownership.get("origin_session_id"),
                    *(root.get("sessions") or ()),
                )
                if isinstance(s, str) and s
            }
            session_hit = sorted(root_sessions & commit_sessions) if commit_sessions else []

            if codename:
                wid_short = codename_attribution.worktree_short_id(wid)
                if _matches_suffixed_handle(codename, wid, cn):
                    signals.append({
                        "evidence": "codename-exact",
                        "cell": cell_name,
                        "project": proj,
                        "worktree_id": wid,
                        "codename": cn,
                        "status": status,
                    })
                elif (cn == codename or wid == codename) and branch_hex and wid_short == branch_hex:
                    signals.append({
                        "evidence": "codename-branch-hex",
                        "cell": cell_name,
                        "project": proj,
                        "worktree_id": wid,
                        "codename": cn,
                        "status": status,
                    })
                elif (cn == codename or wid == codename) and session_hit:
                    signals.append({
                        "evidence": "codename-session",
                        "cell": cell_name,
                        "project": proj,
                        "worktree_id": wid,
                        "codename": cn,
                        "status": status,
                        "sessions": session_hit,
                    })
                elif cn == codename or wid == codename:
                    # Bare two-word codename without suffix/session corroboration:
                    # explicitly report as ambiguous (possible cross-machine/archived collision).
                    ambiguous.append({
                        "evidence": "codename-ambiguous",
                        "cell": cell_name,
                        "project": proj,
                        "worktree_id": wid,
                        "codename": cn,
                        "status": status,
                    })

            if root_codename and _matches_suffixed_handle(root_codename, wid, cn):
                signals.append({
                    "evidence": "root-codename-exact",
                    "cell": cell_name,
                    "project": proj,
                    "worktree_id": wid,
                    "codename": cn,
                    "status": status,
                })
            elif session_hit and not (codename and (cn == codename or wid == codename)):
                signals.append({
                    "evidence": "session-binding",
                    "cell": cell_name,
                    "project": proj,
                    "worktree_id": wid,
                    "status": status,
                    "sessions": session_hit,
                })

    return signals, ambiguous, decrypted_owner
