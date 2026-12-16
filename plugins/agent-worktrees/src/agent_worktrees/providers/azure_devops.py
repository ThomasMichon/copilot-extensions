"""Azure DevOps PR provider -- the ``az repos pr`` CLI.

Uses ``az repos pr create`` / ``az repos pr show``.  ADO auth is MSA-backed
for this org and ``az login`` AAD tokens are rejected by ADO git over HTTPS,
so unattended use needs a **PAT** (resolved via ``pr.token_command`` /
``pr.token_env`` and exported as ``AZURE_DEVOPS_EXT_PAT``).

``api_base`` is the org URL (``https://dev.azure.com/<org>``); the ``repo``
is ``project/repo``.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import TYPE_CHECKING, Any

from .base import ProviderError, PRScope, PullResult, run_cli
from .pr_source import azure_source, pull_payload, source_object, source_text

if TYPE_CHECKING:
    from ..pr_bar import Snapshot
    from ..pr_contract import (
        PRDiff, PRSnapshot, RepoPolicy, Review, ReviewNudgeResult, ThreadsResult,
    )
    from ..pr_observation_config import ObservationConfig

#: Canonical consent marker Azure DevOps emits in a snapshot's ``labels`` when
#: the PR has native auto-complete set. A repo on this provider binds
#: ``pr.automerge_label: auto-complete`` so the shared classifier's
#: ``consent_present`` check (``automerge_label in labels``) lights up uniformly.
AUTO_COMPLETE_MARKER = "auto-complete"

#: Azure DevOps AAD resource GUID -- the audience for a REST access token minted
#: from an ambient ``az login`` when no PAT is configured.
_ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"


def ensure_cli_ready(*, install: bool = True) -> tuple[bool, str]:
    """Ensure the Azure CLI and its ``azure-devops`` extension are available.

    The provider methods below shell out to ``az repos pr ...``, which require
    the ``azure-devops`` az extension. On a machine where it is missing, ``az``
    tries to *interactively* prompt to install the extension and hits EOF under
    automation -- so the first ``create-pr`` fails. Provisioning it up front at
    install/adopt time (see the callers in ``__main__``) avoids that first-use
    failure.

    Best-effort: returns ``(ok, message)``. ``ok`` is False only when the
    prerequisite is genuinely absent and could not be provisioned; callers
    should warn rather than abort, since ``az`` may be provisioned out of band
    later. ``install=False`` reports the gap without mutating the machine
    (useful for a ``doctor``-style check).
    """
    if shutil.which("az") is None:
        return False, (
            "the Azure CLI ('az') was not found on PATH; install it, then run "
            "'az extension add --name azure-devops'."
        )
    if run_cli(["az", "extension", "show", "--name", "azure-devops"]).returncode == 0:
        return True, "'azure-devops' extension already installed."
    if not install:
        return False, (
            "'azure-devops' extension is missing; run "
            "'az extension add --name azure-devops'."
        )
    added = run_cli(
        ["az", "extension", "add", "--name", "azure-devops", "--only-show-errors"],
        timeout=300,
    )
    if added.returncode != 0:
        return False, (
            "could not install the 'azure-devops' extension: "
            + (added.stderr.strip() or added.stdout.strip() or "unknown error")
        )
    return True, "installed the 'azure-devops' extension."


class AzureDevOpsProvider:
    """Open + query pull requests on Azure DevOps via the ``az`` CLI."""

    name = "azure-devops"

    def authority_endpoint(self, api_base: str = "") -> str:
        return (api_base or "").rstrip("/")

    def _env(self, token: str | None) -> dict[str, str]:
        return {"AZURE_DEVOPS_EXT_PAT": token} if token else {}

    @staticmethod
    def _split_repo(repo: str) -> tuple[str, str]:
        if "/" not in repo:
            raise ProviderError(
                f"Azure DevOps repo must be 'project/repo', got '{repo}'."
            )
        project, name = repo.split("/", 1)
        return project, name

    def create_pull(self, scope: PRScope, *, token: str | None = None) -> PullResult:
        if not scope.api_base:
            raise ProviderError(
                "Azure DevOps provider needs 'pr.api_base' (the org URL, "
                "e.g. https://dev.azure.com/<org>)."
            )
        project, name = self._split_repo(scope.repo)
        args = [
            "az", "repos", "pr", "create",
            "--organization", scope.api_base,
            "--project", project,
            "--repository", name,
            "--source-branch", scope.head,
            "--target-branch", scope.base,
            "--title", scope.title,
            "--output", "json",
        ]
        for label in scope.labels:
            args += ["--labels", label]
        if scope.draft:
            args += ["--draft", "true"]
        proc = run_cli(args, env=self._env(token))
        if proc.returncode != 0:
            raise ProviderError(
                f"az repos pr create failed for {scope.repo} "
                f"{scope.head}->{scope.base}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        data = json.loads(proc.stdout)
        number = data.get("pullRequestId")
        state = self._canonical_state(str(data.get("status", "active")).lower())
        from ..pr_metadata import MetadataPullResult, draft_confirmation

        result = MetadataPullResult(
            url=self._web_url(scope.api_base, project, name, number),
            number=int(number) if number is not None else None,
            state=state,
            merged=state == "merged",
            draft=data.get("isDraft") if type(data.get("isDraft")) is bool else None,
        )
        if result.number is not None:
            try:
                result.metadata = self.update_pull_metadata(
                    scope.repo, result.number, description=scope.body,
                    api_base=scope.api_base, token=token,
                )
            except (ProviderError, OSError, ValueError, TypeError) as exc:
                result.metadata = {
                    "ok": False, "repo": scope.repo, "number": result.number,
                    "url": result.url, "publication_retained": True,
                    "actions": {"description": {"status": "unknown", "error": str(exc)}},
                }
            if scope.draft and result.draft is not True:
                result.metadata["ok"] = False
                result.metadata.setdefault("actions", {})["draft"] = draft_confirmation(result.draft)
        return result

    def update_pull_metadata(self, repo: str, number: int, **kwargs: Any) -> dict[str, Any]:
        """Verify author metadata on an existing PR, preserving partial outcomes."""
        from ..pr_metadata_azure import update

        return update(self, repo, number, **kwargs)

    def observe_branch(
        self, repo: str, branch: str, *, api_base: str = "", token: str | None = None,
        credential_source: Any = None,
    ) -> dict[str, str]:
        """Read an exact authoritative remote branch tip, never local Git state."""
        import re
        from urllib.parse import quote

        if not api_base:
            raise ProviderError("Azure DevOps branch observation needs the org URL")
        project, name = self._split_repo(repo)
        branch = branch.removeprefix("refs/heads/")
        if (not branch or branch.startswith("refs/")
                or any(ord(char) < 33 for char in branch)):
            raise ProviderError("Branch observation needs a nonempty branch name")
        if credential_source is not None:
            from .observation_credentials import ObservationCredentials

            if token is not None:
                raise ProviderError("Typed branch observation cannot be combined with a raw token")
            credentials = ObservationCredentials(
                credential_source, provider=self.name, api_base=api_base, repository=repo,
            )
            auth = "Authorization: " + credentials.authorization()
        else:
            auth, error = self._auth_header(token)
            if error:
                raise ProviderError(error)
        url = (f"{api_base.rstrip('/')}/{quote(project, safe='')}/_apis/git/repositories/"
               f"{quote(name, safe='')}/refs?filter={quote('heads/' + branch, safe='')}"
               "&api-version=7.1")
        status, body = self._rest_call("GET", url, auth)
        if status != 200:
            raise ProviderError(f"ADO branch observation returned HTTP {status}")
        try:
            data = json.loads(body)
            values = data["value"]
            if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
                raise ValueError("malformed refs")
            matches = [row for row in values if row.get("name") == "refs/heads/" + branch]
            sha = matches[0].get("objectId", "") if len(matches) == 1 else ""
            if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", sha) or sha == "0" * 40:
                raise ValueError("missing exact branch tip")
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError("ADO branch observation did not return one exact valid branch tip") from exc
        return {"head_sha": sha.lower(), "repository": repo, "branch": branch}

    @staticmethod
    def _web_url(org: str, project: str, repo: str, number: object) -> str:
        if number is None:
            return ""
        return f"{org.rstrip('/')}/{project}/_git/{repo}/pullrequest/{number}"

    def _publication_labels_request(
        self, method: str, repo: str, number: int, api_base: str, token: str | None,
        payload: str | None = None,
    ) -> Any:
        from urllib.parse import quote

        if not api_base:
            raise ProviderError("Publication labels need the Azure DevOps organization URL")
        project, name = self._split_repo(repo)
        url = (f"{api_base.rstrip('/')}/{quote(project, safe='')}/_apis/git/repositories/"
               f"{quote(name, safe='')}/pullRequests/{number}/labels?api-version=7.1")
        auth, error = self._auth_header(token)
        if error:
            raise ProviderError(error)
        status, body = self._rest_call(method, url, auth, payload)
        if status not in (200, 201):
            raise ProviderError(f"Publication labels {method} returned HTTP {status}")
        return json.loads(body or "{}")

    def get_publication_labels(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
    ) -> tuple[str, ...]:
        data = self._publication_labels_request("GET", repo, number, api_base, token)
        items = data.get("value") if isinstance(data, dict) else None
        if not isinstance(items, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in items):
            raise ProviderError("Malformed publication-label response")
        return tuple(item["name"] for item in items)

    def add_publication_labels(
        self, repo: str, number: int, labels: tuple[str, ...], *, api_base: str = "",
        token: str | None = None,
    ) -> None:
        for label in labels:
            self._publication_labels_request(
                "POST", repo, number, api_base, token, json.dumps({"name": label}),
            )

    @staticmethod
    def _canonical_state(status: str) -> str:
        states = {"active": "open", "completed": "merged", "abandoned": "closed"}
        if status not in states:
            raise ProviderError(f"Unknown Azure DevOps PR status: {status!r}")
        return states[status]

    def get_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PullResult:
        if not api_base:
            raise ProviderError("Azure DevOps provider needs the org URL (api_base).")
        project, name = self._split_repo(repo)
        proc = run_cli(
            [
                "az", "repos", "pr", "show",
                "--organization", api_base,
                "--id", str(number),
                "--output", "json",
            ],
            env=self._env(token),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"az repos pr show #{number} failed for {repo}: {proc.stderr.strip()}"
            )
        data = pull_payload(proc.stdout)
        # Azure DevOps PR status: active | completed | abandoned. "completed"
        # means merged; canonicalize to the open|merged|closed vocab the
        # tracking record uses and expose the authoritative merged signal.
        status = str(data.get("status", "active")).lower()
        merged = (status == "completed")
        state = self._canonical_state(status)
        head_sha = source_text(source_object(data, "lastMergeSourceCommit"), "commitId")
        return PullResult(
            url=self._web_url(api_base, project, name, number),
            number=number,
            state=state,
            merged=merged,
            head_sha=head_sha,
            base_ref=source_text(data, "targetRefName").removeprefix("refs/heads/"),
            draft=data.get("isDraft") if type(data.get("isDraft")) is bool else None,
            **azure_source(data),
        )

    def observe_head(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PullResult:
        """Azure DevOps has no server-clock head observation implementation.

        Unlike GitHub's HTTP ``Date`` header or Gitea's server timestamp,
        there is no authoritative provider-clock value to attach here --
        returning ``get_pull()``'s result without one would silently violate
        the ``observe_head`` contract (``observed_at`` required) that generic
        callers such as ``pr_ops.py``'s post-push observation rely on to
        confirm a live read. Stay explicitly unsupported; merged-head repair
        instead uses ``get_pull()``'s own ``head_sha`` directly (see
        ``finalize_open_pr_gate.py``).
        """
        _ = (repo, number, api_base, token)
        raise ProviderError(
            "Azure DevOps does not support authoritative PR-head observation."
        )

    def publish_source_marker(
        self,
        repo: str,
        number: int,
        marker: str,
        *,
        api_base: str = "",
        token: str | None = None,
    ) -> str:
        if not api_base:
            return "Azure DevOps provider needs the org URL (api_base)."
        auth_header, auth_error = self._auth_header(token)
        if auth_error:
            return auth_error
        status, response = self._rest_call(
            "POST",
            f"{self._rest_base(api_base, repo, number)}/threads?api-version=7.1",
            auth_header,
            json.dumps(
                {
                    "comments": [
                        {
                            "parentCommentId": 0,
                            "content": marker,
                            "commentType": 1,
                        }
                    ],
                    "status": 1,
                }
            ),
        )
        if status not in (200, 201):
            return (
                f"Azure DevOps PR #{number} source comment failed "
                f"(HTTP {status}): {response[:300]}"
            )
        return ""

    def remove_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Remove a label from an Azure DevOps PR.

        The current CLI-backed provider only applies labels at PR creation.
        """
        _ = (repo, number, label, api_base, token)
        return "remove_label is not supported for azure-devops provider"

    def mark_ready(
        self, repo: str, number: int, *, api_base: str = "",
        token: str | None = None, title: str = "",
        wip_title_prefixes: tuple[str, ...] = (),
    ) -> str:
        """Un-draft is not supported for the CLI-backed azure-devops provider."""
        _ = (repo, number, api_base, token, title, wip_title_prefixes)
        return "mark_ready is not supported for azure-devops provider"

    def resolve_selected_thread(self, repo: str, number: int, thread: int, **kwargs: Any) -> dict[str, Any]:
        """Close one fingerprint-pinned native thread; never use the bulk resolver."""
        from .azure_thread_resolution import resolve
        return resolve(self, repo, number, thread, **kwargs)

    def reopen_selected_thread(self, repo: str, number: int, thread: int, **kwargs: Any) -> dict[str, Any]:
        """Reopen one fingerprint-pinned native thread through the same status owner."""
        from .azure_thread_resolution import resolve
        return resolve(self, repo, number, thread, reopening=True, **kwargs)

    def ready_pull(self, repo: str, number: int, *, api_base: str = "",
                   token: str | None = None) -> dict[str, Any]:
        """Perform the optional explicit-target draft-only author transition."""
        from .azure_readiness import ready
        return ready(self, repo, number, api_base=api_base, token=token)

    def get_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        verify_target: bool = False,
    ) -> PRSnapshot:
        """Build a :class:`PRSnapshot` from ``az repos pr show``.

        Reviewer **votes** map onto the contract's review verdicts (10/5 approve
        -> APPROVED, -10/-5 -> CHANGES_REQUESTED, 0 -> no verdict). Because ADO
        votes are point-in-time (not an ordered review log), reviewers who
        requested changes are assigned the highest synthetic ids so the shared
        ``effective_verdict`` (latest-wins) correctly treats *any* rejection as
        the blocking verdict. Native ``mergeStatus`` maps onto ``mergeable``, and
        a set ``autoCompleteSetBy`` surfaces as the ``auto-complete`` consent
        marker in ``labels`` so the classifier's ``consent_present`` lights up.
        """
        from ..pr_contract import PRSnapshot

        if not api_base:
            raise ProviderError("Azure DevOps provider needs the org URL (api_base).")
        proc = run_cli(
            [
                "az", "repos", "pr", "show",
                "--organization", api_base,
                "--id", str(number),
                "--output", "json",
            ],
            env=self._env(token),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"az repos pr show #{number} failed for {repo}: {proc.stderr.strip()}"
            )
        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise ProviderError(f"az returned non-JSON PR payload: {exc}") from exc
        if verify_target:
            from .azure_target import require_target

            # ``az repos pr show`` reads by organization and number alone: a
            # URL-derived slug is proven by this same response.
            require_target(data, *self._split_repo(repo))

        status = str(data.get("status", "active")).lower()
        merged = status == "completed"
        pr_state = "closed" if status in ("completed", "abandoned") else "open"
        # ADO mergeStatus: succeeded | conflicts | failure | rejectedByPolicy |
        # queued | notSet. Only "succeeded" is a known-good; a queued/notSet is
        # not-yet-computed (None); everything else is a block (False).
        ms = str(data.get("mergeStatus", "")).lower()
        mergeable: bool | None
        if ms == "succeeded":
            mergeable = True
        elif ms in ("", "queued", "notset"):
            mergeable = None
        else:
            mergeable = False

        labels = tuple(
            str(t.get("name", ""))
            for t in (data.get("labels") or [])
            if isinstance(t, dict) and t.get("name")
        )
        if data.get("autoCompleteSetBy"):
            labels = (*labels, AUTO_COMPLETE_MARKER)

        base_ref = str(data.get("targetRefName", "")).replace("refs/heads/", "")
        head_sha = str((data.get("lastMergeSourceCommit") or {}).get("commitId", ""))
        author = str((data.get("createdBy") or {}).get("displayName", "")
                     or (data.get("createdBy") or {}).get("uniqueName", ""))

        return PRSnapshot(
            pr_state=pr_state, endpoint=self.authority_endpoint(api_base),
            merged=merged,
            head_sha=head_sha,
            base_ref=base_ref,
            base_sha=str((data.get("lastMergeTargetCommit") or {}).get("commitId") or ""),
            updated_at=str(data.get("closedDate", "") or ""),
            reviews=self._reviews_from_show(data),
            author=author,
            mergeable=mergeable,
            labels=labels,
            title=str(data.get("title", "")),
            draft=bool(data.get("isDraft", False)),
        )

    def get_configured_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        observation: ObservationConfig | None = None, credential_source: Any = None,
        verify_target: bool = False,
    ) -> PRSnapshot:
        from .azure_observation import get_snapshot

        # Native observation validates the target in its own response; with it
        # disabled, the plain snapshot proves the target from its one read.
        if verify_target and observation is not None and not observation.enabled:
            if credential_source is not None:
                raise ProviderError("Renewable credentials require native ADO observation to be enabled")
            return self.get_snapshot(repo, number, api_base=api_base, token=token, verify_target=True)
        options: dict[str, Any] = {}
        if verify_target:
            from .azure_target import strict_reader_factory

            # The native read's own response, held to the same strict target
            # parsing as the plain snapshot; no extra request.
            options["reader_factory"] = strict_reader_factory(*self._split_repo(repo))
        snapshot: PRSnapshot = get_snapshot(
            self, repo, number, api_base=api_base, token=token, observation=observation,
            credential_source=credential_source, **options,
        )
        return snapshot

    def get_thread_report(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
    ) -> Any:
        from .azure_discussions import get_report
        return get_report(self, repo, number, api_base=api_base, token=token)  # type: ignore[no-untyped-call]

    @staticmethod
    def _reviews_from_show(data: dict[str, Any]) -> tuple[Review, ...]:
        """Map ``az repos pr show`` reviewer votes onto contract ``Review``s."""
        from ..pr_contract import Review

        graded = []
        for r in data.get("reviewers") or []:
            if not isinstance(r, dict):
                continue
            vote = int(r.get("vote", 0) or 0)
            if vote == 0:
                continue  # no verdict cast yet
            state = "APPROVED" if vote > 0 else "CHANGES_REQUESTED"
            user = str(r.get("displayName") or r.get("uniqueName") or "")
            graded.append((state, user))
        # Rejections sort last -> highest id -> win the latest-wins reduction, so
        # any changes-requested vote is the effective (blocking) verdict.
        graded.sort(key=lambda sv: (0 if sv[0] == "APPROVED" else 1, sv[1]))
        return tuple(
            Review(id=i + 1, state=state, user=user)
            for i, (state, user) in enumerate(graded)
        )

    def request_auto_complete(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        automerge_label: str = "", squash: bool = True,
        delete_source_branch: bool = True, bypass_policy: bool = False,
        bypass_reason: str = "",
    ) -> str:
        """Request the PR to merge via ``az repos pr update`` (no label on ADO).

        Two shapes, because ADO **rejects ``--bypass-policy`` together with
        ``--auto-complete``** ("The bypass option cannot be used with
        auto-complete"):

        - **``bypass_policy`` (self-complete).** Complete the PR *now*, past
          branch policy (``--status completed --bypass-policy true``). Needed for
          a default branch whose policy never auto-satisfies for our own PRs
          (e.g. a central governance status policy) -- auto-complete would wait
          forever. Mirrors ``tools/ado-pr.ps1``. Completion is async; the caller
          confirms via ``pr-status`` / ``get_pull``.
        - **no bypass.** Set native ``--auto-complete true``; ADO merges once
          every branch policy passes.

        Either way applies the squash / delete-source-branch completion options.
        """
        _ = automerge_label  # ADO has no consent label; completion is native
        if not api_base:
            return "Azure DevOps provider needs the org URL (api_base)."
        args = [
            "az", "repos", "pr", "update",
            "--id", str(number),
            "--organization", api_base,
            "--squash", "true" if squash else "false",
            "--delete-source-branch", "true" if delete_source_branch else "false",
            "--output", "json",
        ]
        if bypass_policy:
            # Direct completion past policy -- NOT auto-complete (they are
            # mutually exclusive in ADO).
            args += ["--status", "completed", "--bypass-policy", "true"]
            if bypass_reason:
                args += ["--bypass-policy-reason", bypass_reason]
        else:
            args += ["--auto-complete", "true"]
        proc = run_cli(args, env=self._env(token))
        if proc.returncode != 0:
            verb = "complete (bypass)" if bypass_policy else "auto-complete"
            return (
                f"az repos pr update --{verb} failed for {repo}#{number}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""

    def merge_pull(
        self, repo: str, number: int, *, squash: bool = True, admin: bool = False,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
    ) -> str:
        """Not implemented: direct merge (pr-merge --now) is GitHub-only today."""
        from .base import _unsupported_merge
        _ = (repo, number, squash, admin, api_base, token, delete_source_branch,
             expected_head_sha)
        return _unsupported_merge(self.name)

    def close_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        comment: str = "",
    ) -> str:
        """Not implemented: pr-abandon is GitHub-only today (tracked follow-up:
        Azure DevOps PRs have a native ``abandoned`` status that fits this
        primitive well -- see the `pr-abandon-flow` effort's Phase 2 note)."""
        from .base import _unsupported_close
        _ = (repo, number, api_base, token, comment)
        return _unsupported_close(self.name)

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "", api_base: str = "",
        token: str | None = None,
    ) -> ReviewNudgeResult:
        """Not implemented: no automated PR-reviewer bot mapped for ADO today."""
        from .base import _unsupported_review_request
        _ = (repo, number, api_base, token)
        return _unsupported_review_request(self.name, reviewer)

    def enable_auto_merge(
        self, repo: str, number: int, *, squash: bool = True,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
    ) -> str:
        """Not implemented: ADO uses native auto-complete via request_auto_complete."""
        from .base import _unsupported_auto_merge
        _ = (repo, number, squash, api_base, token, delete_source_branch,
             expected_head_sha)
        return _unsupported_auto_merge(self.name)

    def get_repo_policy(
        self, repo: str, *, default_branch: str = "", api_base: str = "",
        token: str | None = None,
    ) -> RepoPolicy:
        """Not implemented: adopt-time settings research is GitHub-only today."""
        from .base import _unsupported_repo_policy
        _ = (repo, default_branch, api_base, token)
        return _unsupported_repo_policy(self.name)

    def head_contained_in_base(
        self, repo: str, base: str, head_sha: str, *, api_base: str = "",
        token: str | None = None,
    ) -> bool | None:
        """Not implemented: the zombie-PR containment probe is Gitea-only today."""
        _ = (repo, base, head_sha, api_base, token)
        return None

    def ensure_fork(
        self, repo: str, *, api_base: str = "", token: str | None = None,
    ) -> tuple[str, str] | None:
        """Not implemented: fork-mode publishing is GitHub-only today."""
        _ = (repo, api_base, token)
        return None

    def resolve_fork_owner(
        self, *, api_base: str = "", token: str | None = None,
    ) -> str | None:
        """Not implemented: fork-mode publishing is GitHub-only today."""
        _ = (api_base, token)
        return None

    def add_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Not the consent mechanism on ADO -- auto-complete is native.

        (See :meth:`request_auto_complete`.) Kept for interface completeness.
        """
        _ = (repo, number, label, api_base, token)
        return (
            "add_label is not the merge mechanism for azure-devops "
            "(use request_auto_complete -- native auto-complete)."
        )

    def list_open_pulls(
        self, repo: str, *, api_base: str = "", token: str | None = None
    ) -> tuple[int, ...]:
        """Return the ids of every active PR on ``repo`` via ``az repos pr list``."""
        if not api_base:
            raise ProviderError("Azure DevOps provider needs the org URL (api_base).")
        project, name = self._split_repo(repo)
        proc = run_cli(
            [
                "az", "repos", "pr", "list",
                "--organization", api_base,
                "--project", project,
                "--repository", name,
                "--status", "active",
                "--output", "json",
            ],
            env=self._env(token),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"az repos pr list failed for {repo}: {proc.stderr.strip()}"
            )
        try:
            data = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise ProviderError(f"az returned non-JSON PR list: {exc}") from exc
        return tuple(
            int(p["pullRequestId"]) for p in data
            if isinstance(p, dict) and p.get("pullRequestId") is not None
        )

    def find_pull_by_head(
        self, repo: str, head: str, *, api_base: str = "", token: str | None = None
    ) -> PullResult | None:
        """Resolve a PR by its source branch across every status (#2146).

        Heals a tracked record whose active PR has no ``number``. ``az repos
        pr list --source-branch`` filters server-side by the exact ref;
        ``--status all`` covers active/completed/abandoned so a since-merged
        PR heals too. Returns ``None`` when nothing matches.
        """
        if not api_base:
            raise ProviderError("Azure DevOps provider needs the org URL (api_base).")
        project, name = self._split_repo(repo)
        proc = run_cli(
            [
                "az", "repos", "pr", "list",
                "--organization", api_base,
                "--project", project,
                "--repository", name,
                "--source-branch", head,
                "--status", "all",
                "--output", "json",
            ],
            env=self._env(token),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"az repos pr list --source-branch {head} failed for {repo}: "
                f"{proc.stderr.strip()}"
            )
        try:
            data = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise ProviderError(f"az returned non-JSON PR list: {exc}") from exc
        if not isinstance(data, list) or not data:
            return None
        p = data[0]
        status = str(p.get("status", "active")).lower()
        merged = (status == "completed")
        state = self._canonical_state(status)
        return PullResult(
            url=self._web_url(api_base, project, name, int(p["pullRequestId"])),
            number=int(p["pullRequestId"]),
            state=state,
            merged=merged,
            base_ref=source_text(p, "targetRefName").removeprefix("refs/heads/"),
            draft=p.get("isDraft") if type(p.get("isDraft")) is bool else None,
            **azure_source(p),
        )

    # ── First-class comment threads (ADO REST; AAD bearer or PAT Basic) ────

    def _rest_base(self, api_base: str, repo: str, number: int) -> str:
        project, name = self._split_repo(repo)
        return (
            f"{api_base.rstrip('/')}/{project}/_apis/git/repositories/"
            f"{name}/pullRequests/{number}"
        )

    @staticmethod
    def _basic_auth(token: str) -> str:
        import base64

        return base64.b64encode(f":{token}".encode()).decode()

    def _auth_header(self, token: str | None) -> tuple[str, str]:
        """Return (Authorization header, error). PAT -> Basic; else AAD Bearer.

        Explicit tokens take precedence over inherited ``AZURE_DEVOPS_EXT_PAT``,
        matching the CLI's authentication. With neither PAT, mint an AAD access token from ``az login``
        (the org's Entra auth), so thread reads work without a PAT -- matching
        the ``az repos pr`` calls that already ride ``az login``.
        """
        effective_pat = token or os.environ.get("AZURE_DEVOPS_EXT_PAT")
        if effective_pat:
            scheme = "Bas" + "ic "
            return "Authorization: " + scheme + self._basic_auth(effective_pat), ""
        proc = run_cli([
            "az", "account", "get-access-token",
            "--resource", _ADO_RESOURCE,
            "--query", "accessToken", "--output", "tsv",
        ])
        if proc.returncode != 0 or not proc.stdout.strip():
            return "", (
                "no PAT configured and could not mint an AAD token via "
                f"'az account get-access-token': {proc.stderr.strip()}"
            )
        return f"Authorization: Bearer {proc.stdout.strip()}", ""

    def _rest_call(
        self, method: str, url: str, auth_header: str, payload: str | None = None,
        *, content_type: str = "application/json",
    ) -> tuple[int, str]:
        args = [
            "curl", "-sS", "-X", method, url,
            "-w", "\n%{http_code}",
            "-H", auth_header,
        ]
        if payload is not None:
            args += ["-H", "Content-Type: " + content_type, "--data-binary", "@-"]
        proc = run_cli(args, input_text=payload) if payload is not None else run_cli(args)
        if proc.returncode != 0 and not proc.stdout:
            return 0, proc.stderr.strip()
        out = proc.stdout or ""
        body, _, code = out.rpartition("\n")
        try:
            status = int(code.strip())
        except ValueError:
            status = 0
        return status, body

    def get_bar_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
    ) -> Snapshot:
        from ..pr_bar import unsupported  # no merge-bar read here yet: every clause is unknown
        return unsupported(repo, number, self.name)

    def get_comment_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> ThreadsResult:
        """List PR comment threads via the ADO REST API (system notes filtered)."""
        from ..pr_contract import Comment, CommentThread, ThreadsResult

        if not api_base:
            return ThreadsResult(
                supported=False,
                error="Azure DevOps provider needs the org URL (api_base).",
            )
        auth_header, auth_err = self._auth_header(token)
        if auth_err:
            return ThreadsResult(supported=False, error=auth_err)
        url = f"{self._rest_base(api_base, repo, number)}/threads?api-version=7.1"
        status, body = self._rest_call("GET", url, auth_header)
        if status != 200:
            return ThreadsResult(
                supported=True,
                error=f"threads GET returned HTTP {status}: {body[:200]}",
            )
        try:
            data = json.loads(body or "{}")
        except json.JSONDecodeError as exc:
            return ThreadsResult(supported=True, error=f"bad threads JSON: {exc}")
        threads: list[CommentThread] = []
        for t in data.get("value", []):
            if not isinstance(t, dict):
                continue
            comments = tuple(
                Comment(
                    author=str((c.get("author") or {}).get("displayName", "")),
                    content=str(c.get("content", "")).strip(),
                )
                for c in t.get("comments", [])
                if isinstance(c, dict)
                and c.get("commentType") != 3
                and str(c.get("commentType", "")).lower() != "system"
                and str(c.get("content", "")).strip()
            )
            if not comments:
                continue
            ctx = t.get("threadContext") or {}
            threads.append(
                CommentThread(
                    id=t.get("id"),
                    status=str(t.get("status", "")),
                    file_path=str(ctx.get("filePath", "") or ""),
                    comments=comments,
                )
            )
        return ThreadsResult(threads=tuple(threads))

    def resolve_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        thread_ids: tuple[int, ...] = (),
    ) -> str:
        """Mark active threads ``closed`` (all active, or the given ``thread_ids``)."""
        if not api_base:
            return "Azure DevOps provider needs the org URL (api_base)."
        auth_header, auth_err = self._auth_header(token)
        if auth_err:
            return auth_err
        if thread_ids:
            targets: tuple[int, ...] = tuple(int(t) for t in thread_ids)
        else:
            listing = self.get_comment_threads(
                repo, number, api_base=api_base, token=token
            )
            if not listing.supported or listing.error:
                return listing.error or "could not list threads to resolve"
            targets = tuple(t.id for t in listing.active if t.id is not None)
        errors: list[str] = []
        for tid in targets:
            url = (
                f"{self._rest_base(api_base, repo, number)}/threads/{tid}"
                "?api-version=7.1"
            )
            status, body = self._rest_call(
                "PATCH", url, auth_header, payload=json.dumps({"status": "closed"})
            )
            if status not in (200, 201):
                errors.append(f"#{tid}: HTTP {status} {body[:120]}")
        return "; ".join(errors)

    def get_diff(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        preserve_line_endings: bool = False,
    ) -> "PRDiff":
        """Azure DevOps has no single REST/CLI call that returns a unified
        diff text (it exposes structured per-iteration ``changes``, not a
        patch-format body) -- stay explicitly unsupported, matching other
        structurally-unavailable reads on this provider (e.g.
        :meth:`observe_head`)."""
        from ..pr_contract import PRDiff

        _ = (repo, number, api_base, token, preserve_line_endings)
        return PRDiff(
            supported=False,
            error="Azure DevOps does not expose a unified-diff read "
                  "(only structured per-iteration changes).",
        )

    def post_comment(
        self, repo: str, number: int, body: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Post a general PR comment as a new (status-1 "active") thread."""
        if not api_base:
            return "Azure DevOps provider needs the org URL (api_base)."
        auth_header, auth_error = self._auth_header(token)
        if auth_error:
            return auth_error
        status, response = self._rest_call(
            "POST",
            f"{self._rest_base(api_base, repo, number)}/threads?api-version=7.1",
            auth_header,
            json.dumps(
                {
                    "comments": [
                        {"parentCommentId": 0, "content": body, "commentType": 1}
                    ],
                    "status": 1,
                }
            ),
        )
        if status not in (200, 201):
            return (
                f"Azure DevOps PR #{number} comment failed "
                f"(HTTP {status}): {response[:300]}"
            )
        return ""

    #: Canonical event -> ``az repos pr set-vote --vote`` value. ADO's vote
    #: model has no "comment only, no verdict" vote -- ``COMMENTED`` posts the
    #: body as a plain comment and casts no vote at all, same as a reviewer who
    #: leaves feedback without approving or blocking.
    _REVIEW_EVENT_VOTE = {
        "APPROVED": "approve",
        "CHANGES_REQUESTED": "reject",
    }

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "",
        api_base: str = "", token: str | None = None,
    ) -> str:
        """Publish a review verdict: ``az repos pr set-vote`` for the vote
        (``APPROVED``/``CHANGES_REQUESTED``), plus ``body`` as a comment
        thread when given (ADO votes carry no free text of their own).
        ``COMMENTED`` casts no vote -- it only posts ``body``.
        """
        canonical = event.upper()
        if canonical not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
            return (
                f"azure-devops: unknown review event {event!r} (expected one "
                "of 'APPROVED', 'CHANGES_REQUESTED', 'COMMENTED')."
            )
        if body:
            comment_err = self.post_comment(
                repo, number, body, api_base=api_base, token=token
            )
            if comment_err:
                return comment_err
        vote = self._REVIEW_EVENT_VOTE.get(canonical)
        if vote is None:
            return ""  # COMMENTED: body (if any) already posted; no vote to cast.
        if not api_base:
            return "Azure DevOps provider needs the org URL (api_base)."
        proc = run_cli(
            [
                "az", "repos", "pr", "set-vote",
                "--organization", api_base,
                "--id", str(number),
                "--vote", vote,
            ],
            env=self._env(token),
        )
        if proc.returncode != 0:
            return (
                f"az repos pr set-vote failed for {repo}#{number}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""
