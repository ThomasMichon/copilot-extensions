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


def enrich_pr_rows_from_local_git(
    repo_slug: str, rows: list[dict[str, Any]], *, match_patch_id: bool = False,
) -> list[dict[str, Any]]:
    """Populate PR-side ``commit_sessions`` and optional ``patch_id`` from local git objects.

    Uses only already-present local objects in the registered anchor checkout
    (zero extra network or provider calls). Returns enriched shallow copies of
    *rows* so provider inventory records are never mutated in place.
    """
    resolved = _find_local_anchor_for_slug(repo_slug)
    if resolved is None or not rows:
        return list(rows)
    anchor, default_branch = resolved
    anchor_str = str(anchor)

    default_base = f"origin/{default_branch}"
    if git_ops.git("rev-parse", "--verify", default_base, cwd=anchor_str, check=False, timeout=5).returncode != 0:
        default_base = default_branch

    enriched: list[dict[str, Any]] = []
    for row in rows:
        head_sha = str(row.get("head_sha") or "")
        if not head_sha:
            enriched.append(row)
            continue
        need_sessions = "commit_sessions" not in row
        need_patch = match_patch_id and not row.get("patch_id")
        if not need_sessions and not need_patch:
            enriched.append(row)
            continue
        exists = git_ops.git(
            "cat-file", "-e", f"{head_sha}^{{commit}}", cwd=anchor_str, check=False, timeout=5,
        )
        if exists.returncode != 0:
            enriched.append(row)
            continue

        base_sha = str(row.get("base_sha") or "")
        base_commit = ""
        if base_sha:
            chk = git_ops.git(
                "cat-file", "-e", f"{base_sha}^{{commit}}", cwd=anchor_str, check=False, timeout=5,
            )
            if chk.returncode == 0:
                mb = git_ops.git("merge-base", base_sha, head_sha, cwd=anchor_str, check=False, timeout=10)
                base_commit = mb.stdout.strip() if mb.returncode == 0 else base_sha
        if not base_commit:
            mb = git_ops.git("merge-base", default_base, head_sha, cwd=anchor_str, check=False, timeout=10)
            base_commit = mb.stdout.strip() if mb.returncode == 0 else ""

        updates: dict[str, Any] = {}
        if need_sessions:
            rev_range = f"{base_commit}..{head_sha}" if base_commit and base_commit != head_sha else head_sha
            log_proc = git_ops.git(
                "log", "-n", "50", "--format=%B", rev_range,
                cwd=anchor_str, check=False, timeout=10,
            )
            if log_proc.returncode == 0 and log_proc.stdout:
                found_sessions = sorted(set(_COPILOT_SESSION_RE.findall(log_proc.stdout)))
                if found_sessions:
                    updates["commit_sessions"] = found_sessions
        if need_patch and base_commit and base_commit != head_sha:
            pid = pr_patch_ids._patch_id(base_commit, head_sha, cwd=anchor_str)
            if pid:
                updates["patch_id"] = pid
        enriched.append({**row, **updates} if updates else row)
    return enriched


def _find_local_anchor_for_slug(repo_slug: str) -> tuple[Path, str] | None:
    """Resolve a registered local anchor checkout matching *repo_slug*."""
    target = repo_slug.lower()
    try:
        entries = repos.list_repos()
    except Exception:
        return None
    for entry in entries:
        if not entry.remote:
            continue
        slug = git_ops.slug_from_url(entry.remote)
        if slug and slug.lower() == target:
            try:
                anchor = repos.registered_entry_root(entry)
            except Exception:
                continue
            if (anchor / ".git").exists():
                return anchor, entry.default_branch or "main"
    return None


def collect_local_git_signals(
    repo_slug: str, config: cfg.Config, *, match_patch_id: bool = False,
) -> dict[str, Any] | None:
    """Collect local-only Git worktree and ref ownership signals for *repo_slug*.

    Explicitly inspects ONLY physical worktrees, ``refs/heads/``, and
    ``refs/agent-worktrees/`` -- never ``refs/remotes/*`` -- so fetched
    upstream PR branches on other machines never false-positive as local
    ownership.
    """
    resolved = _find_local_anchor_for_slug(repo_slug)
    if resolved is None:
        return None
    anchor, default_branch = resolved
    anchor_str = str(anchor)

    wt_proc = git_ops.git(
        "worktree", "list", "--porcelain", cwd=anchor_str, check=False, timeout=15,
    )
    worktrees: list[dict[str, Any]] = []
    if wt_proc.returncode == 0 and wt_proc.stdout:
        current: dict[str, str] = {}
        raw_wts: list[dict[str, str]] = []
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

        base_ref = f"origin/{default_branch}"
        if match_patch_id:
            chk = git_ops.git("rev-parse", "--verify", base_ref, cwd=anchor_str, check=False, timeout=5)
            if chk.returncode != 0:
                base_ref = default_branch

        anchor_resolved = anchor.resolve()
        for item in raw_wts:
            wt_path = item.get("worktree", "")
            head = item.get("HEAD", "")
            branch = item.get("branch", "").removeprefix("refs/heads/")
            entry: dict[str, Any] = {"path": wt_path, "head": head, "branch": branch}
            if match_patch_id and wt_path and head:
                try:
                    is_anchor = Path(wt_path).resolve() == anchor_resolved
                except OSError:
                    is_anchor = wt_path == anchor_str
                if not is_anchor:
                    mb = git_ops.git("merge-base", base_ref, head, cwd=anchor_str, check=False, timeout=10)
                    base_sha = mb.stdout.strip() if mb.returncode == 0 else ""
                    if base_sha and base_sha != head:
                        pid = pr_patch_ids._patch_id(base_sha, head, cwd=anchor_str)
                        if pid:
                            entry["patch_id"] = pid
            worktrees.append(entry)

    ref_proc = git_ops.git(
        "for-each-ref", "--format=%(objectname) %(refname)",
        "refs/heads", "refs/agent-worktrees",
        cwd=anchor_str, check=False, timeout=15,
    )
    local_refs: list[dict[str, str]] = []
    if ref_proc.returncode == 0 and ref_proc.stdout:
        for line in ref_proc.stdout.splitlines():
            sha, sep, ref = line.partition(" ")
            if sep and sha and ref:
                local_refs.append({"sha": sha, "ref": ref})

    return {
        "anchor": anchor_str,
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
    for wt in value["worktrees"]:
        if (
            not isinstance(wt, dict)
            or any(not isinstance(wt.get(k), str) for k in ("path", "head", "branch"))
            or ("patch_id" in wt and not isinstance(wt["patch_id"], str))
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
    if codename and codename == bare and short == suffix:
        return True
    return bool(codename and codename_attribution.public_codename(codename, worktree_id) == handle)


def correlate_pr_signals(
    pr_row: dict[str, Any],
    cells: list[dict[str, Any]],
    *,
    identity_key: bytes | None | object = _UNRESOLVED_KEY,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Correlate one open PR against Tier-0 decrypted identity and all cell signals.

    Returns ``(signals, ambiguous_matches, decrypted_owner)``.
    """
    signals: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    decrypted_owner: dict[str, Any] | None = None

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

        # 4. Local-only Git worktree and ref signals (require commit or content match --
        # never attribute solely by branch name, which collides with fork PRs on e.g. `main`).
        git_sig = obs.get("git_signals")
        if isinstance(git_sig, dict):
            for wt in git_sig.get("worktrees", ()):
                reasons: list[str] = []
                if head_sha and wt.get("head") == head_sha:
                    reasons.append("head-sha")
                if pr_patch_id and wt.get("patch_id") == pr_patch_id:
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
