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

from . import config as cfg, git_ops, identity_marker, pr_patch_ids, repos
from .providers import attribution as attr

_SUFFIXED_HANDLE_RE = re.compile(r"^([a-z0-9]+-[a-z0-9]+)-([0-9a-f]{4})\Z")
_BRANCH_HEX_RE = re.compile(r"-([0-9a-f]{4})\Z")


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


def decode_pr_attribution(source_attribution: dict[str, Any] | None) -> dict[str, Any] | None:
    """Best-effort local Tier-0 decryption of an ``enc=`` marker (0 network)."""
    if not isinstance(source_attribution, dict):
        return None
    enc = source_attribution.get("enc")
    if not isinstance(enc, str) or not enc:
        return None
    try:
        payload = identity_marker.decrypt_identity_payload(enc)
        return {"status": "decoded", "payload": payload}
    except identity_marker.IdentityMarkerError as exc:
        return {"status": "unavailable", "error": str(exc)}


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
    match = _SUFFIXED_HANDLE_RE.fullmatch(handle)
    if not match:
        return False
    bare, suffix = match.group(1), match.group(2)
    return worktree_id == handle or (codename == bare and worktree_id.endswith(f"-{suffix}"))


def correlate_pr_signals(
    pr_row: dict[str, Any], cells: list[dict[str, Any]],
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
    decoded = decode_pr_attribution(source_attr)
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

        # 4. Local-only Git worktree and ref signals
        git_sig = obs.get("git_signals")
        if isinstance(git_sig, dict):
            for wt in git_sig.get("worktrees", ()):
                reasons: list[str] = []
                if head_sha and wt.get("head") == head_sha:
                    reasons.append("head-sha")
                if head_ref and wt.get("branch") == head_ref:
                    reasons.append("branch")
                if pr_patch_id and wt.get("patch_id") == pr_patch_id:
                    reasons.append("patch-id")
                if reasons:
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
                matched_ref = (
                    (head_sha and ref.get("sha") == head_sha)
                    or (head_ref and (rname == f"refs/heads/{head_ref}" or f"/{head_ref}/" in rname))
                )
                if matched_ref:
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
                if _matches_suffixed_handle(codename, wid, cn):
                    signals.append({
                        "evidence": "codename-exact",
                        "cell": cell_name,
                        "project": proj,
                        "worktree_id": wid,
                        "codename": cn,
                        "status": status,
                    })
                elif (cn == codename or wid == codename) and branch_hex and wid.endswith(f"-{branch_hex}"):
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
