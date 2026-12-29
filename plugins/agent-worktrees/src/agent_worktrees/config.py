"""Config loading and machine detection.

Reads per-project config from ~/.{project}/config.yaml and provides
typed access. Runtime lives at ~/.agent-worktrees/ (shared across
projects); per-project state at ~/.{project}/.

The active project is resolved from the current working directory (git-like),
or an explicit ``--project``; it is threaded in-process, not read from
``$WORKTREE_PROJECT``.
"""

from __future__ import annotations

import contextlib
import os
import re
import socket as socket
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from dataclasses import replace as replace
from pathlib import Path
from typing import Any, Literal, cast

import yaml as yaml
from machine_transport import MachineEntry as MachineEntry, SSHEnvironment as SSHEnvironment
from machine_transport import find_machine_entry as _mt_find_machine_entry
from machine_transport import machine_name  # noqa: F401 (re-export)
from machine_transport import detect_platform as detect_platform
from machine_transport import find_machine_metadata as _mt_find_machine_metadata
from machine_transport import merge_machines_yaml as _mt_merge_machines_yaml  # noqa: F401 (acquisition seam)
from machine_transport import normalize_machine_entries as _mt_normalize_machine_entries  # noqa: F401 (acquisition seam)
from machine_transport import parse_machines_yaml_file as _mt_parse_machines_yaml_file  # noqa: F401 (acquisition seam)

from . import config_acquisition
from . import project_context
from .project_context import project_scope as project_scope
from . import machine_registry_acquisition
from .machine_registry_acquisition import load_machines_yaml_report as load_machines_yaml_report
from .config_acquisition import (
    _load_config_d_report as _load_config_d_report,
    _load_yaml_safe_report as _load_yaml_safe_report,
    load_config_report as load_config_report,
)

from . import config_migrations as config_migrations
from . import inrepo_config_source, project_state, publication_deadline, registry_paths
from . import machine_instructions
from .codename_config import CodenameConfig, parse_codename
from .pr_observation_config import ObservationConfig, parse_observation
from .pr_publication_config import PublicationChecksConfig, parse_publication_checks, parse_string_tuple
from .pr_publication_labels import PublicationOrigin, parse_origin
from .pr_related_binding import parse_repository
from .runtime_paths import resolve_venv_python
from .config_cache import (  # noqa: F401 (re-exported)
    ConfigCacheSession,
    cached_load_config_scope,
    memoize_in_scope,
)

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROJECT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_ASSIGNMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_YamlSafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

# In-repo, committed config carrying *repo-level policy/settings* (shared
# across every machine that checks out the repo), as opposed to the
# machine-local ``~/.{project}/config.yaml`` which carries machine-specific
# paths. It is the **base** layer for a repo's settings; the machine-local
# ``repos.<name>`` block overrides it per key. The schema is **flat
# repo-settings** (no ``anchor`` / ``worktree_root`` -- those are machine
# paths -- and no ``repos:`` map).
# Preferred location is the shared plugin namespace
# ``<anchor>/.copilot-extensions/agent-worktrees/config.yaml``. Legacy
# ``<anchor>/.agent-worktrees/config.yaml`` and the older single-file
# ``<anchor>/.agent-worktrees.yaml`` (which carried only a ``pr:`` block) are
# still read as back-compat fallbacks. ``.agent-worktrees/`` remains the
# canonical home for sibling committed files such as ``machines.yaml``.
CANONICAL_INREPO_CONFIG_DIR = Path(".copilot-extensions") / "agent-worktrees"
LEGACY_INREPO_CONFIG_DIRNAME = (
    "." "agent-worktrees"  # marketplace-isolation: allow legacy-compatibility
)
INREPO_CONFIG_DIRNAME = LEGACY_INREPO_CONFIG_DIRNAME
INREPO_CONFIG_FILENAME = ".agent-worktrees.yaml"  # legacy single-file fallback
MARKETPLACE_OVERLAYS_DIR = CANONICAL_INREPO_CONFIG_DIR / "marketplaces"
# Global, machine-wide config: the user-owned BASE layer holding only
# machine-wide settings -- top-level ``srcroot`` / ``machine`` / ``platform`` /
# ``copilot_profiles`` / ``auto_fast_forward`` /
# ``headless`` / ``agendas``. It never carries
# per-repo settings or a registry of repos/machines; the full merged config for
# a target repo is computed on demand by ``load_config``. Lives at
# ``~/.agent-worktrees/config.yaml`` (the shared runtime root).
GLOBAL_CONFIG_FILENAME = "config.yaml"

AGENDA_DEFAULT_OFF = "off"
AGENDA_DEFAULT_EXPECTED = "expected"
AGENDA_DEFAULT_VALUES: tuple[str, ...] = (AGENDA_DEFAULT_OFF, AGENDA_DEFAULT_EXPECTED)

DEFAULT_UPDATE_PARALLELISM = 3
MAX_UPDATE_PARALLELISM = 4


def parse_update_parallelism(value: object) -> int:
    """Return bounded worker count (1..4, default 3) from file-backed ``update_parallelism``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_UPDATE_PARALLELISM
    return max(1, min(MAX_UPDATE_PARALLELISM, value))


def agenda_policy_error(value: object) -> str | None:
    """Return a validation message for an ``agendas`` mapping, else ``None``."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return "agendas must be a mapping (for example 'agendas: {default: expected}')"
    unknown = sorted(str(key) for key in value if key != "default")
    if unknown:
        return f"agendas has unknown key(s): {', '.join(unknown)} (supported: default)"
    if "default" not in value:
        return None
    default = value["default"]
    # YAML 1.1 reads a bare ``off`` as boolean false; accept that spelling.
    if default is False:
        return None
    if isinstance(default, str) and default.strip().lower() in AGENDA_DEFAULT_VALUES:
        return None
    return (
        f"agendas.default must be one of {', '.join(AGENDA_DEFAULT_VALUES)} "
        f"(got {default!r})"
    )


def parse_agenda_default(value: object) -> str:
    """Return the normalized ``agendas.default`` policy; raise on invalid input."""
    error = agenda_policy_error(value)
    if error:
        raise ValueError(error)
    if not isinstance(value, dict):
        return AGENDA_DEFAULT_OFF
    default = value.get("default", AGENDA_DEFAULT_OFF)
    if default is False:
        return AGENDA_DEFAULT_OFF
    return str(default).strip().lower()


class ProjectNotRegisteredError(ValueError):
    """No repository registration resolved for the requested local project."""


@dataclass(frozen=True)
class CopilotProfile:
    """A named Copilot backend configuration."""

    name: str
    label: str
    env: dict[str, str] = field(default_factory=dict)
    copilot_args: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ProfileAssignmentPolicy:
    """Effective user-armed policy over existing named Copilot profiles."""

    name: str = ""
    mode: str = ""
    armed: bool = False
    profiles: tuple[str, ...] = ()
    assignment_label: str = ""
    eligible_lanes: tuple[str, ...] = ("new", "handoff-cutover")
    error: str = ""
    repository_error: str = ""


# Synthetic default when no profiles are configured.
DEFAULT_PROFILE = CopilotProfile(name="cloud", label="☁️  Cloud (GitHub)")

# The vocabulary ``pr_contract.RepoPolicy.viewer_permission`` /
# ``providers.actor_viewer_permission()`` normalize every provider's live,
# per-identity permission read to (see #2433's ``actor_merge_authority``).
# ``"none"`` is a confident no-access read, distinct from an *unresolved* read
# (empty string / unsupported provider), which callers must treat as unknown,
# never as this level. Ordered lowest -> highest so a resolver can
# compare/clamp against it. Excluding ``"none"``, this also matches the role
# vocabulary the GitHub Inside Microsoft ACL policy uses for its own ``role:``
# values (Read/Triage/Write/Maintain -- Admin is never grantable via that ACL).
GITHUB_ROLE_LEVELS: tuple[str, ...] = (
    "none", "read", "triage", "write", "maintain", "admin",
)


@dataclass(frozen=True)
class ForkConfig:
    """How ``create-pr`` should publish a PR head when a role can't push to
    the repo directly (see ``efforts/active/role-aware-fork-pr-flow`` in
    copilot-extensions).

    ``enabled`` on the base ``pr.fork`` block is a repo-wide default; a role
    override (``pr.roles.<role>.fork``) may turn it on/off for just that role
    without repeating the other fields. When active, ``create-pr`` publishes
    the PR head to the caller's fork instead of ``repo.remote`` and opens the
    PR with a ``<fork-owner>:<branch>`` head. GitHub-only today; the
    fork-push/PR-open integration in ``create_pr`` itself is a later phase of
    the same effort, not yet implemented -- this config shape is accepted and
    parsed now so repos can declare intent ahead of that landing. Other
    providers ignore this block.
    """

    enabled: bool = False
    remote: str = "fork"    # local git remote name used for the fork
    owner: str = ""         # explicit fork-owner override; "" = caller's own account


@dataclass(frozen=True)
class PRRoleOverride:
    """Per-role overrides layered onto the repo's base ``PRConfig`` (see
    ``efforts/active/role-aware-fork-pr-flow`` in copilot-extensions).

    Keyed in ``PRConfig.roles`` by one of ``GITHUB_ROLE_LEVELS``. Every field
    is optional (``None`` = inherit the base ``PRConfig`` value unchanged) so a
    role only needs to state what's *different* about its flow -- e.g. a
    ``write``-permission "Contributor" role might set ``merge_actor=""`` (never
    self-merge; derive to reviewer/consent-gate) and ``fork=ForkConfig(enabled=True)``,
    while a ``maintain``-permission "Maintainer" role keeps the repo's default
    ``submitter-direct`` merge_actor and leaves ``fork`` unset (direct push).
    """

    reviewer: str | None = None
    review_blocking: bool | None = None
    self_approve: bool | None = None
    merge_actor: str | None = None
    fork: ForkConfig | None = None


#: The three supported `pr.source_attribution` values -- see `PRConfig`'s
#: docstring for what each means. Tightened from a bare `bool | str` so the
#: type itself documents (and a type checker enforces) that no other string
#: is ever a valid value here.
SourceAttribution = bool | Literal["codename"]


@dataclass(frozen=True)
class PRConfig:
    """Pull-request workflow configuration for a managed repo.

    When ``enabled`` is false (the default), the repo uses the direct-push
    finalization flow unchanged.  When enabled, finalization runs the
    PR-based flow (see ``docs/plans/pr-workflow.md`` in test-chamber).

    ``required`` is the enforcement switch.  With ``enabled`` alone, PR mode
    is *available* but optional: ``push-changes``/``finalize`` only take the
    PR path once a PR record exists (a ``create-pr`` was run), otherwise they
    finalize direct-to-master.  With ``required: true`` the direct-to-master
    path is **refused** -- ``push-changes`` (and the unmerged-work guard in
    ``finalize``) will not push to the default branch; the only way to land
    work is ``create-pr`` -> open PR -> merge.  Setting ``required: true``
    implies ``enabled: true``.

    ``strategy`` selects the default *disposition* after ``create-pr`` --
    it does not control squash timing (squashing always happens at
    ``create-pr``):

    - ``detach``    -- finalize immediately (rare opt-out; needs operator
                       approval); resume via a fresh ``create`` workflow.
    - ``keep-alive`` -- keep iterating on review feedback. Safe default;
                        unset falls back here, never to ``detach``.
    """

    enabled: bool = False
    required: bool = False         # enforce PRs: refuse direct-to-master
    provider: str = "gitea"        # gitea | github | azure-devops
    repository: str = ""          # explicit checkout-free related PR target
    strategy: str = "keep-alive"   # default disposition: keep-alive | detach
    branch_prefix: str = "feature"
    # ``head_scheme`` selects how create-pr *publishes* the PR head (#1815) --
    # its NAME + push mechanism. It does NOT change the local worktree, which
    # ALWAYS lands on the squashed commit: HEAD stays on ``worktree/<id>`` and
    # the branch is never reset off it (#1804), under either scheme.
    #
    # - ``refspec`` (default, #1815/#1899) -- push ``worktree/<id>`` directly to
    #   the PR head ref via a refspec (no local feature branch; PR head named
    #   ``pr/<slug>``). Requires every PR-mode repo's pre-push hook to allow the
    #   mediated refspec push (a multi-machine system hook that blocks ``worktree/*`` by ref
    #   name must honor ``AGENT_WORKTREES_PR_PUSH=1`` first -- see test-chamber
    #   #1815/#1889). A parallel ``--new`` PR auto-falls-back to a snapshot ref.
    # - ``snapshot`` (legacy/compatible) -- copy the squashed commit onto a
    #   separate local ``{prefix}/<slug>`` branch (older ``feature/`` namespace)
    #   and push that. Needs no pre-push-hook cooperation, so it is the safe
    #   opt-out for a repo whose hook still blocks the refspec push.
    #   ``worktree/<id>`` keeps the squashed commit either way (sits ahead of
    #   master while the PR is open; a later ``git sync`` reconciles it on merge).
    #
    # ``head_pattern`` is the PR head-name template (tokens ``{prefix}``, ``{slug}``,
    # ``{suffix}``, ``{username}``, ``{machine}``, ``{topic}``). Empty means the
    # provider-aware default: Azure DevOps uses ``user/{username}/{slug}-{suffix}``;
    # all other providers fall back to the scheme default (``pr/{slug}-{suffix}``
    # under ``refspec`` and ``{prefix}/{slug}-{suffix}`` under ``snapshot`` /
    # ``feature/<slug>``). A caller-supplied ``--topic`` is only folded into those
    # generated defaults automatically; an explicit pattern must reference
    # ``{topic}`` itself to use it.
    head_scheme: str = "refspec"   # refspec (default) | snapshot
    head_pattern: str = ""         # empty -> provider-aware default (see above)
    push_timeout_seconds: float = cast(float, getattr(publication_deadline, "DEFAULT_PUSH_TIMEOUT"))
    # Provider endpoint: required for self-hosted Gitea and Azure DevOps;
    # GitHub defaults to its public API. A token_command (printing a token)
    # takes precedence over token_env; GitHub otherwise uses gh auth. ``labels``
    # are applied to every opened PR (``{machine}`` is templated). ``auto_open``
    # is **opt-in** (default False): only when a repo sets it true does
    # ``create-pr`` open the PR via the provider; otherwise the branch is just
    # pushed and PR creation is left to the agent (manual flow).
    api_base: str = ""
    token_env: str = ""
    token_command: str = ""
    labels: tuple[str, ...] = ()
    publication_origin: PublicationOrigin | None = None
    publication_origin_active: bool = False
    auto_open: bool = False        # opt-in: open the PR via the provider after push
    # Embed source-worktree provenance in a hidden PR-body marker:
    # - "codename" (default, effort codename-attribution-by-default) -- a
    #   public-safe marker carrying ONLY the worktree's assigned codename
    #   (see `agent_worktrees.codename`) -- no machine, worktree id,
    #   session, or timestamp. Lets an author trace a stalled PR back to
    #   its worktree without publishing anything that decodes on its own.
    #   A repo with a custom `codename.wordlist_path` configured is
    #   excluded from this implicit default at ALLOCATION time (see
    #   `codename_tracking`/`CodenameAttributionPolicyError`) -- it must
    #   set this key explicitly before a new codename may be assigned.
    # - False -- no marker at all. The fully anonymous opt-out.
    # - True -- the full raw marker (worktree id, machine, session, head).
    #   Closed-circuit systems only; never a public repo.
    source_attribution: SourceAttribution = "codename"
    # Whether ``pr.source_attribution`` was an explicit key in the merged
    # raw config, versus omitted entirely (both parse ``source_attribution``
    # above to the same ``"codename"`` value, indistinguishable from each
    # other on that field alone). The migration audit (Phase 5,
    # `providers.attribution.audit_source_attribution_risk`) needs this
    # distinction to report "absent (defaults to 'codename')" accurately
    # rather than always describing an omitted key as an explicit
    # `codename`.
    source_attribution_configured: bool = False
    # Markdown headings whose sections must contain visible text before
    # create-pr may auto-open a PR. Empty keeps the generic default permissive.
    required_body_sections: tuple[str, ...] = ()
    # Review-vocabulary binding (the "multi-machine system hook" for the pr-* command
    # family: pr-watch / pr-merge / pr-status). The plugin ships these EMPTY so
    # it stays provider-generic -- a repo with no binding gets a no-op, never a
    # crash. The multi-machine system supplies its vocabulary in .agent-worktrees/config.yaml
    # (e.g. automerge_label: auto-merge; hold_labels: [do-not-merge,
    # needs-rebase, wip]; wip_title_prefixes: ["wip:", "[wip]", "draft:", ...]).
    #
    # - ``automerge_label``    -- the label whose presence signals MERGE CONSENT
    #   (pr-merge applies it after an approval; think ADO's "auto-complete").
    #   Empty => no auto-merge mechanism is configured, so pr-merge declines
    #   rather than guessing a label. "Consent" is the *concept*; this field
    #   names the concrete *label* that expresses it.
    # - ``hold_labels``        -- labels that BLOCK consent/merge (an explicit
    #   hold, or a state needing author action such as a rebase).
    # - ``wip_title_prefixes`` -- case-insensitive title prefixes treated as
    #   work-in-progress (never eligible for consent).
    #
    # Verdict semantics (approve / request-changes / comment) are NOT a binding:
    # they are intrinsic to the review backend and live in the provider. A
    # ``review:*`` status tag needs no binding -- it is simply neither the
    # auto-merge label nor a hold label, so the classifier ignores it.
    automerge_label: str = ""
    hold_labels: tuple[str, ...] = ()
    wip_title_prefixes: tuple[str, ...] = ()
    # ── Auto-complete completion policy (consumed when pr-merge requests
    # auto-complete). ``automerge_label`` is the abstract "merge consent /
    # auto-complete requested" marker: gitea/github apply it as a real label;
    # Azure DevOps has *native* auto-complete (no label) and emits the marker in
    # a snapshot only once auto-complete is set. These knobs shape ADO's native
    # completion and the eligibility gate:
    #
    # - ``approval_required`` -- must a PR be APPROVED before pr-merge requests
    #   completion? True (default) preserves the review-gated shape. False suits
    #   a self-complete repo (we own the merge): eligible when simply not
    #   changes-requested (no approval vote needed).
    # - ``allow_stale_approval`` -- may an approval submitted against an older
    #   head still authorize completion when the live PR is otherwise mergeable?
    #   False by default; enable only where repository policy permits it.
    # - ``dismiss_stale_reviews`` -- does THIS repo's branch protection
    #   dismiss an approval on head movement? ``None`` (default) = unknown;
    #   ``adopt`` writes ``true``/``false`` from a live read. Confirmed
    #   ``false`` lets an approval survive a clean rebase (copilot-extensions
    #   #2060) -- layered under ``allow_stale_approval``, not a replacement.
    # - ``squash`` / ``delete_source_branch`` -- ADO auto-complete options.
    # - ``bypass_policy`` / ``bypass_reason`` -- complete PAST branch policies
    #   (for a default branch whose policy never auto-satisfies for our own PRs,
    #   e.g. a central governance status policy). ADO-only; ignored elsewhere.
    approval_required: bool = True
    allow_stale_approval: bool = False
    dismiss_stale_reviews: bool | None = None
    squash: bool = True
    delete_source_branch: bool = True
    bypass_policy: bool = False
    bypass_reason: str = ""
    # ── PR-flow legibility matrix (surfaced as agent reminders by the pr-*
    # verbs via ``pr_contract.pr_reminder``). These describe *who does what* so
    # a calling agent is reminded of THIS repo's rules + correct next step and
    # never has to remember or guess the per-repo flow. All optional + defaulted
    # -> backward-compatible; empty means "derive / unknown" and the classifier
    # falls back to today's behavior.
    #
    # - ``reviewer``        -- who reviews: ``"copilot"`` (a bot PR reviewer),
    #   ``"agent:<name>"`` (a designated reviewer agent), ``"external"``, or
    #   ``""`` (none/unknown).
    # - ``review_blocking`` -- is the review a merge GATE (must approve) rather
    #   than a non-blocking advisory pass?
    # - ``review_latency_hint`` -- rough human hint for how long review takes
    #   (e.g. ``"~2m"``), shown by pr-watch so an agent knows how long to wait.
    # - ``self_approve``    -- legacy provider capability: may the submitter
    #   satisfy a provider-specific approval step? This (or ``merge_actor:
    #   submitter-direct``) selects the ``pr-self-merge`` profile. It never
    #   means a GitHub author should cast an approving review on their own PR.
    # - ``merge_actor``     -- how the merge is performed. **Only
    #   ``"submitter-direct"`` is consumed as an input today**: it (or
    #   ``self_approve``) selects the ``pr-self-merge`` profile. The other modes
    #   a flow can report -- ``reviewer`` (the reviewer merges) and
    #   ``consent-gate`` (a consent label triggers the gate) -- are **derived**
    #   from ``automerge_label`` / ``self_approve`` by ``classify_pr_flow`` and
    #   are not (yet) accepted here; setting them has no effect. Leave ``""`` to
    #   derive the mode.
    # - ``conflict_retriggers_review`` -- does a post-approval rebase+push send
    #   the PR back through review? (informs the conflict-path reminder.)
    reviewer: str = ""
    review_blocking: bool = False
    review_latency_hint: str = ""
    self_approve: bool = False
    merge_actor: str = ""
    conflict_retriggers_review: bool = True
    # ── Merge/update policy defaults (repo-overridable; #225). Express the
    # multi-machine system's default PR-flow policy so every pr-* surface reports it and the
    # update/merge paths honor it. All optional + defaulted -> backward
    # compatible. Provider-neutral: each provider maps the policy or reports
    # "unsupported" and falls back.
    #
    # - ``branch_update_strategy`` -- how a PR branch is brought current against
    #   a moved base: ``"rebase"`` (default; linear history, the tool's
    #   squash-then-force-push model) or ``"merge"`` (merge the base in, for a
    #   repo that forbids force-pushes / rebases).
    # - ``merge_strategy`` -- how the final merge is performed: ``"squash"``
    #   (default) | ``"merge"`` | ``"rebase"``. Honors a repo that only allows a
    #   subset of methods. (Distinct from the ADO auto-complete ``squash`` knob
    #   above, which shapes ADO's native completion options.)
    # - ``prefer_auto_merge`` -- when True (default), pr-merge prefers the
    #   provider's CI-gated native auto-merge/auto-complete over an immediate
    #   merge, so the merge waits on required checks; falls back to a direct
    #   merge where the provider offers no auto-merge.
    branch_update_strategy: str = "rebase"
    merge_strategy: str = "squash"
    prefer_auto_merge: bool = True
    # ── Role-aware PR flow (see ``efforts/active/role-aware-fork-pr-flow`` in
    # copilot-extensions). ``roles`` maps a GitHub permission level
    # (``GITHUB_ROLE_LEVELS``) to a ``PRRoleOverride`` layered onto this
    # PRConfig for a caller resolved at that level. Empty (the default) means
    # every caller gets the same flow, exactly today's behavior. ``fork`` is
    # the repo-wide fork-publish default (see ``ForkConfig``); a role may
    # override it via its own ``fork`` field.
    roles: dict[str, PRRoleOverride] = field(default_factory=dict)
    fork: ForkConfig = field(default_factory=ForkConfig)
    # Free-text repo guidance surfaced by every pr_reminder().
    notes: str = ""
    shadow_only: bool = False
    observation: ObservationConfig | None = None
    publication_checks: PublicationChecksConfig | None = None

    def __post_init__(self) -> None:
        publication_deadline.validate(self.push_timeout_seconds)
        if type(self.shadow_only) is not bool:
            raise ValueError("pr.shadow_only must be a boolean")


@dataclass(frozen=True)
class RepoConfig:
    """Configuration for a single managed repository."""

    anchor: str
    worktree_root: str
    default_branch: str = "master"
    remote: str = "origin"
    launch: dict[str, list[str]] = field(default_factory=dict)
    launch_recovery: dict[str, list[str]] = field(default_factory=dict)
    copilot_path: dict[str, str] = field(default_factory=dict)
    """Optional Copilot executable, keyed by platform ("windows" / "linux").
    The normalized launcher uses this instead of the ``copilot`` command on
    PATH. Values may use the standard launch placeholders. Declaring it forces
    the normalized launcher so the selection composes with setup hooks,
    environment priming, profiles, resume, and ACP launches. An explicit
    ``launch`` template remains authoritative and ignores this setting."""
    setup_hook: dict[str, str] = field(default_factory=dict)
    """Optional repo **session setup hook**, keyed by platform ("windows" /
    "linux"). The value is a path to a script (relative to ``anchor`` unless
    absolute) that agent-worktrees' normalized launcher runs -- passing context
    by argument (``-Machine`` / ``-Recovery``), not ambient env -- *before* it
    execs Copilot. The hook does repo-specific work (vault, MCP) and returns; it
    does NOT launch Copilot itself. Declaring it opts the repo into the
    normalized launch flow (inverting the legacy ``setup.ps1``-as-launch)."""
    env_script: dict[str, str] = field(default_factory=dict)
    """Optional repo **environment-priming script**, keyed by platform
    ("windows" / "linux"). The value is a path to a shell/batch script (relative
    to ``anchor`` unless absolute) that the normalized launcher runs and whose
    *resulting environment is captured and applied to the Copilot exec*. This is
    the crucial difference from ``setup_hook``: a setup hook runs as a **child
    process** so its env is discarded, whereas ``env_script`` is sourced/called
    in the launcher's own shell (Windows: ``call <script>`` then snapshot ``set``;
    POSIX: ``source`` with ``set -a``) so the vars it exports reach Copilot. It
    exists for **Windows enlistment-style repos** whose build tooling only works
    inside an environment a setup script establishes dynamically (e.g. an
    Office/SPO ``OpenEnlistment.bat`` that sets OTOOLS/VC++/SDK vars + PATH). A
    plain ``copilot`` in such a repo can read code but cannot build; declaring
    ``env_script`` makes the base-repo agent build-ready with no hand-authored
    launch wrapper. Runs on every launch **including recovery** (the build env is
    always needed) and opts the repo into the normalized launcher (like
    ``setup_hook``); it is ignored when an explicit ``launch`` template is set."""
    session_path: dict[str, list[str]] = field(default_factory=dict)
    """Optional directories the normalized launcher prepends to ``PATH`` before
    launch, keyed by platform. Each entry is templated (``{work_dir}``,
    ``{anchor}``, ``{machine}``, ``{repo_name}``) -- e.g.
    ``["{work_dir}/tools/bin"]``. The generic mechanism that lets a repo expose
    its tool binstubs without an ambient PATH export in a setup script."""
    session_env: dict[str, str] = field(default_factory=dict)
    """Optional environment variables the launch plan applies to the Copilot
    session (e.g. ``COPILOT_FEATURE_FLAGS``). Merged into the plan ``env`` by
    ``_build_env`` (below the profile, so a profile can override). This is how a
    repo contributes session env **without** an ambient export in a setup script
    -- and it works with the normalized launcher, where the repo setup hook runs
    as a child process and therefore cannot set env for the Copilot exec."""
    validate_paths: list[str] = field(default_factory=list)
    validate_hook: dict[str, list[str]] = field(default_factory=dict)
    update_controller: dict[str, str] = field(default_factory=dict)
    """Optional repo-relative Python controller for an ordinary project update."""
    service_paths: list[str] = field(default_factory=list)
    bootstrap_services: list[str] = field(default_factory=list)
    """Optional additional service names (from ``service_paths`` manifests)
    that the normalized launcher's pre-launch check must keep current before
    starting Copilot, alongside agent-worktrees itself. The launcher is
    provider-neutral and declares no facility- or repo-specific service names
    by default; a repo opts a service into this launch-blocking check
    explicitly here (e.g. ``bootstrap_services: [vault]``) rather than the
    launcher assuming any particular name exists."""
    post_install_hook: dict[str, list[str]] = field(default_factory=dict)
    pr: PRConfig = field(default_factory=PRConfig)
    codename: CodenameConfig = field(default_factory=CodenameConfig)
    """Per-repo codename-generation settings (built-in neutral generator by
    default; an adopter may configure a declarative wordlist file -- see
    ``codename_config.py`` / ``codename.py``)."""
    base_repo: bool = False
    """When true, this repo is driven in **base-repo (no-worktree)** mode: the
    anchor checkout is used directly and no worktree is ever created. Used to
    adopt repos that do not support worktrees (e.g. an enlistment-based monorepo)
    so agent-bridge can launch an ACP agent against the anchor via a custom
    ``launch`` command. Configured entirely from the user-local
    ``~/.<project>/config.yaml`` overlay -- nothing is written into the repo."""
    stateless: bool = False
    """When true, this repo is a **stateless harness**: shareable control-plane
    intelligence only, no personal state -- routed to a separately-bound
    **knowledge repo** (top-level ``knowledge_repo``; see
    :attr:`Config.knowledge_repo`). The state-root resolver defaults
    effort/vision/log writes into that checkout instead of the harness tree.
    Declared in the repo's own committed ``<anchor>/.agent-worktrees/config.yaml``
    (``stateless: true``). **Implies** :attr:`requires_external_state_root`.
    See the ``stateless-harness`` vision."""
    requires_external_state_root: bool = False
    """When true, personal state (efforts/visions/logs) **must** be written to a
    separately-bound external **knowledge repo**, not into this repo's checkout.
    The state-root resolver routes there and **refuses** (rather than falling
    back to the launch repo) when nothing is bound. The explicit,
    plugin-facing knob ``efforts``/``visions`` key on; **decoupled** from
    :attr:`stateless` (a repo can require external state without being a
    fully guarded stateless harness), but ``stateless: true`` **implies** it.
    **Default false**. Declared in ``<anchor>/.agent-worktrees/config.yaml``."""
    require_application_readiness: bool = field(default=False, kw_only=True)
    """Require the selected Machines owner's read-only required-module observation
    before ordinary New authoring. Does not install or acquire authentication."""
    compose_knowledge_plugins: bool = True
    """Opt out of personal plugin composition without disabling state pairing."""
    copilot_plugin_profile: str | None = field(default=None, kw_only=True)
    """Optional anchor-relative JSON tool settings, independent of personal composition."""
    knowledge_only: bool = False
    """When true, this repo is a **knowledge-only companion**: it exists
    solely to be carved as the paired ``-k`` knowledge worktree of some other
    project's **stateless harness** (see :attr:`stateless` /
    :attr:`Config.knowledge_repo`), never to be driven directly. Declaring it
    (in the repo's own committed ``<anchor>/.agent-worktrees/config.yaml``):

    * ``cmd_create``/the interactive new-worktree flow **refuses** a
      standalone worktree for this repo (the internal pairing carve in
      :func:`_carve_paired_knowledge` bypasses this gate, so pairing is
      unaffected).
    * binstub install/reconcile **skips** installing this repo's own
      ``<repo>`` binstub.
    * the Picker/Worktree Manager's top-level launchable project list
      **excludes** it (a paired ``-k`` sibling row -- the existing ``⚭``
      marker -- still renders it).

    **Default false.** Orthogonal to :attr:`stateless`/
    :attr:`requires_external_state_root` (those describe the *harness* side of
    a pairing; this describes the *knowledge* side). The registry-level
    ``repo_class`` counterpart is ``"knowledge"`` (see
    ``agent_worktrees.repos.VALID_CLASSES``) -- set that too via
    ``repos add/update --class knowledge`` so ``repos list`` reflects it."""


@dataclass(frozen=True)
class Config:
    """Top-level project configuration."""
    srcroot: str
    machine: str
    platform: str
    configured_machine: str | None = field(default=None, kw_only=True)
    repo_name: str = ""
    repos: dict[str, RepoConfig] = field(default_factory=dict)
    knowledge_repo: str = ""
    """Name of the **knowledge repo** this machine routes personal state to when
    the launch repo is a **stateless harness** (see :attr:`RepoConfig.stateless`).
    Machine-local only -- carried in ``~/.<project>/config.yaml`` (top-level
    ``knowledge_repo:``), never committed into the shareable harness tree, so a
    fork or a different operator changes only their own machine-local pointer.
    Name-only: the checkout path is resolved via the repos registry
    (``agent-worktrees repos find <name>``). Consumed by the state-root resolver.
    Empty means unbound -- the resolver then refuses to silently write state into
    the harness. See the ``stateless-harness`` vision."""
    knowledge_preferences: object = None
    """Optional machine-local accepted preference source; never an effective binding."""
    copilot_profiles: list[CopilotProfile] = field(default_factory=list)
    profile_assignment: ProfileAssignmentPolicy | None = None
    headless: bool = False
    """When true, the project is driven via CLI only -- its bare binstub
    invocation lists worktrees instead of launching an interactive Copilot
    session. Used to control external repos (e.g. copilot-extensions) whose
    worktree lifecycle is managed from another project's session."""
    auto_fast_forward: bool = True
    """When true (the default), resuming a clean worktree that is strictly
    behind its upstream default branch fast-forwards it before launch, so
    the session and setup script see an up-to-date tree.  Only ever a
    fast-forward (clean + no local commits ahead); dirty/ahead/diverged
    worktrees are left untouched.  Set false to opt out of auto-update."""
    agenda_default: str = AGENDA_DEFAULT_OFF
    """Portable ``agendas.default`` (``off``/``expected``); guidance only."""
    default_copilot_account: str = ""
    """This machine's default **Copilot CLI** login (distinct from ``gh``'s
    ``account_map``) for a repo with no explicit per-repo override.
    Machine-local policy, not a portable knowledge-repo preference. Resolves
    machine-local ``config.yaml`` > global ``~/.agent-worktrees/config.yaml``
    only. Empty means no machine-wide preference. See
    ThomasMichon/copilot-extensions#3296."""
    copilot_identity_switch_enabled: bool = False
    """Master switch for :mod:`copilot_identity`; default false, config-file based. See docs/config-reference.md."""
    update_parallelism: int = DEFAULT_UPDATE_PARALLELISM
    """Bounded worker count (1..4, default 3) for planned runtime updates; config-file based."""
    checkout_free_pr: dict[str, PRConfig] = field(default_factory=dict, kw_only=True)
    explicit_pr_target: RepoConfig | None = field(default=None, kw_only=True, repr=False)
    ordinary_provenance: dict[str, Any] = field(default_factory=dict, kw_only=True)

    @property
    def default_repo(self) -> RepoConfig:
        """Return the default repo for this project.

        Looks up ``self.repo_name`` in the repos map first, then falls
        back to the sole entry if there is exactly one repo.  Raises
        ``KeyError`` otherwise.
        """
        if self.repo_name in self.repos:
            return self.repos[self.repo_name]
        if len(self.repos) == 1:
            return next(iter(self.repos.values()))
        raise KeyError(
            f"No repo '{self.repo_name}' in config and multiple repos defined. "
            f"Available: {', '.join(self.repos)}"
        )

# --- Machine registry ---
#
# The dataclasses and parsing/matching logic are the shared
# ``machine_transport`` library (vendored, not duplicated -- see its own
# README's "Why this exists"). ``SSHEnvironment``/``MachineEntry`` are
# re-exported (imported at module top) under their historical names so every
# existing ``cfg.MachineEntry``/``cfg.SSHEnvironment`` reference keeps
# working unchanged -- they ARE the shared library's classes, not a copy.


def machines_yaml_path(repo_dir: str | Path, *, config: Config | None = None) -> Path:
    """Resolve the ``machines.yaml`` path for a repo.

    Canonical location is the in-repo ``.agent-worktrees/machines.yaml`` (agent-*
    plugin config belongs in the plugin's ``.agent-*/`` folder, alongside
    ``config.yaml`` / ``related.yaml``). Falls back to the legacy repo-root
    ``machines.yaml`` when the canonical file is absent, so existing repos keep
    working until migrated. Prefers the canonical path when both exist.

    **Knowledge overlay (config-graft, E1e):** when ``repo_dir`` is the **stateless
    launch harness** and has no ``machines.yaml`` of its own, redirect to the bound
    **knowledge repo's** ``machines.yaml`` -- the machine topology is personal
    reference config that lives in the knowledge repo, not the shareable harness
    tree. This is the config-READ axis (distinct from the state-root, the
    personal-state *write* destination); it makes every ``load_machines_yaml``
    caller knowledge-aware without changing its call. The redirect only fires for
    the launch/default repo, never an arbitrary ``repo_dir`` (a product repo with
    no ``machines.yaml`` still reports its own canonical path, unchanged).
    """
    return cast(Callable[..., Path], machine_registry_acquisition.path)(repo_dir, config=config)


def _overlay_machines_yaml_path(
    repo_dir: str | Path, *, config: Config | None = None,
) -> Path | None:
    """Resolve the knowledge-repo overlay's ``machines.yaml`` for a stateless
    launch harness, via the state-root config-source seam. Fail-safe -> ``None``.

    Only redirects when ``repo_dir`` is the launch/default repo AND that repo
    requires an external state root -- so a plain product repo without a
    ``machines.yaml`` is never silently redirected.
    """
    return cast(Callable[..., Path | None], machine_registry_acquisition.overlay)(repo_dir, config=config)


def _parse_machines_yaml_file(
    path: Path, *, require_alias: bool = True,
) -> dict[str, MachineEntry]:
    """Parse one ``machines.yaml`` file's ``machines:`` block into entries.

    Delegates to the shared ``machine_transport`` parser with
    ``require_alias=True``: agent-worktrees' CLI dispatch paths always treat
    "present in ``ssh_environments``" as "has a usable alias" -- an
    environment entry naming an environment but carrying no ``alias:`` is
    dropped entirely here (not kept with ``alias=""``), preserving this
    module's own historical behavior exactly.
    """
    return cast(Callable[..., dict[str, MachineEntry]], machine_registry_acquisition.parse)(
        path, require_alias=require_alias,
    )


def load_machines_yaml(
    repo_dir: str | Path, *, config: Config | None = None, require_alias: bool = True,
) -> dict[str, MachineEntry]:
    """Additively merge the canonical in-repo + legacy root ``machines.yaml``
    (returning only whichever was found first -- the prior bug, #7914 --
    silently dropped every machine in the other file facility-wide). The
    canonical entry wins a key collision; the two files carry disjoint keys
    in practice.
    """
    return cast(Callable[..., dict[str, MachineEntry]], machine_registry_acquisition.load)(
        repo_dir, config=config, require_alias=require_alias,
    )


_MACHINES_PATH_OWNER = machines_yaml_path
_MACHINES_OVERLAY_OWNER = _overlay_machines_yaml_path
_MACHINES_PARSE_OWNER = _parse_machines_yaml_file
_MACHINES_LOAD_OWNER = load_machines_yaml


def find_machine_entry(
    entries: dict[str, MachineEntry], name: str, *, execution_platform: str | None = None,
) -> MachineEntry | None:
    """Resolve a key, alias, hostname or display name case-insensitively.

    Execution context disambiguates physical metadata shared by native and guest
    registrations. Without it, strict selection is unchanged. Return None when
    no entry matches; ambiguous or conflicting selections raise.
    """
    return _mt_find_machine_entry(
        entries, name, reject_ambiguous=True, execution_platform=execution_platform,
    )


def find_machine_metadata(
    entries: dict[str, MachineEntry], name: str,
) -> MachineEntry | None:
    """Guest identity may borrow host metadata, never host execution ownership."""
    return _mt_find_machine_metadata(entries, name)


def detect_machine(
    repo_dir: str | Path | None = None, *, value: str | None = None,
    config: Config | None = None,
) -> str:
    """Local execution name; preserve native aliases, qualify WSL guest keys."""
    from .machine_identity import load_execution_registry, resolve_execution_machine

    return resolve_execution_machine(
        value if value is not None else socket.gethostname(),
        guest=detect_platform() == "wsl", configured=value is not None,
        load_entries=(lambda: load_execution_registry(repo_dir, config=config))
        if repo_dir is not None else None,
    )


def render_copilot_instructions(
    entry: MachineEntry, project: str = "", *, machine: str = "",
) -> str:
    """Render machine context through the public platform-detection seam."""
    return machine_instructions.render_copilot_instructions(
        entry, project, machine=machine, platform=detect_platform(),
        hostname=socket.gethostname(),
    )


def _home() -> Path:
    """Cross-platform home directory, with a sandbox-root override.

    ``AGENT_HOME`` (when set) replaces ``~/`` as the root under which the whole
    agent-* state tree lives -- ``~/.agent-worktrees``, ``~/.<project>``,
    ``~/.copilot/installed-plugins``, the pivots dir, etc. It relocates *only*
    that harness state, deliberately **not** the real home: ``gh``/``ssh``/git
    credentials still resolve from the actual ``~/`` (via ``USERPROFILE``/
    ``HOME``), so a sandbox can run the live stack against real auth without
    stomping -- or being stomped by -- the active deployment. This is the seam
    the ``preview-picker`` harness and any isolated test deployment use.
    """
    from .install_root import home_dir

    return home_dir()


def copilot_home(*, fallback_home: Path | None = None) -> Path:
    """Return Copilot CLI home ($COPILOT_HOME if absolute, else ~/.copilot)."""
    override = os.environ.get("COPILOT_HOME", "").strip()
    if override and os.path.isabs(override):
        return Path(override)
    return (fallback_home if fallback_home is not None else Path.home()) / ".copilot"


# ── Active project (in-process, git-like context) ───────────────────────
# The active project is resolved once per invocation from the current working
# directory (or an explicit ``--project``) and threaded in-process here -- it is
# NOT read from ambient environment variables. ``main()`` sets it after CWD/flag
# resolution; every consumer reads it through ``project_name()``.
#
# There is deliberately no "assumed CWD" override: when ``--project`` targets a
# project the caller is not already inside, ``main()`` performs a real
# ``os.chdir`` to that project's anchor (git ``-C`` semantics), so *every* code
# path -- worktree-id inference, repo discovery, git subprocesses -- resolves
# consistently from the process's actual working directory.
_ACTIVE_PROJECT: str | None = None


def set_active_project(name: str | None) -> None:
    """Set the in-process active project (resolved from CWD or ``--project``)."""
    global _ACTIVE_PROJECT
    value = name.strip() if name else None
    if not project_context.select_scoped(value):
        _ACTIVE_PROJECT = value


def active_project() -> str | None:
    """Return the in-process active project name, or ``None`` if unresolved."""
    return project_context.active_project(_ACTIVE_PROJECT)


def project_name() -> str:
    """Return the in-process active project name (resolved from CWD or ``--project``).

    Resolution is git-like: the active project is derived from the current
    directory (or an explicit ``--project``) by ``main()`` and threaded in
    process -- it is **not** read from ``$WORKTREE_PROJECT`` (the transitional
    env fallback was retired once the shell layer migrated to CWD/``--project``;
    cwd-resolution effort Phase 3). Raises ``RuntimeError`` when no project could
    be resolved -- callers that must render without context (e.g. the ``repos``
    usage banner) catch it and fall back to the generic binstub name.
    """
    name = (active_project() or "").strip()
    if not name:
        raise RuntimeError(
            "No active project could be resolved. agent-worktrees discovers its "
            "context from the current directory (like git); run from inside a "
            "managed repo or worktree, or pass --project <name>."
        )
    if not _PROJECT_NAME_RE.match(name):
        raise ValueError(
            f"Invalid project name: {name!r}. "
            "Must be 1-64 alphanumeric/dash/dot/underscore characters."
        )
    return name


def legacy_install_dir() -> Path:
    """Legacy shared runtime root (``~/.agent-worktrees/``)."""
    return _home() / ".agent-worktrees"  # marketplace-isolation: allow legacy compatibility root


def install_dir() -> Path:
    """Control/monitor namespace; suite registries are separate in an app footprint."""
    from .install_root import install_dir as resolve_install_dir

    return resolve_install_dir()


def project_dir(name: str | None = None) -> Path:
    """Per-project config/state root in legacy or validated cell scope."""
    project = name or project_name()
    legacy = _home() / f".{project}"
    return project_state.project_state_root(project, legacy)


def default_config_path() -> Path:
    """Return the machine-local config path for the active project."""
    return project_dir() / "config.yaml"


def global_config_path() -> Path:
    """Return the global, machine-wide config path (lowest config tier)."""
    return registry_paths.registry_path(
        GLOBAL_CONFIG_FILENAME, legacy_root=legacy_install_dir()
    )


def inrepo_config_path(anchor: str | Path) -> Path:
    """Return the preferred in-repo config path for an anchor."""
    return Path(anchor) / CANONICAL_INREPO_CONFIG_DIR / GLOBAL_CONFIG_FILENAME


def legacy_inrepo_config_path(anchor: str | Path) -> Path:
    """Return the legacy directory-form in-repo config path for an anchor."""
    return Path(anchor) / LEGACY_INREPO_CONFIG_DIRNAME / GLOBAL_CONFIG_FILENAME


def _machine_config_layers(
    path: Path, *, project: str | None = None, fallback_project: str | None = None,
    strict: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    return config_acquisition.machine_layers(
        path, project=project, fallback_project=fallback_project, strict=strict,
    )


def load_configuration_identity(
    path: Path | None = None, *, project: str | None = None,
    fallback_project: str | None = None, absolute_only: bool = False,
) -> Config:
    """Read native identity data without acquiring launch or publication policy."""
    from .configuration_identity import load_identity

    return load_identity(
        path, project=project, fallback_project=fallback_project, absolute_only=absolute_only,
    )


def _load_config_uncached(
    path: Path | None = None,
    *,
    include_control_plane_related_pr: bool = True,
    include_knowledge_preferences: bool = True,
    project: str | None = None,
    _machine_binding: dict[str, str] | None = None,
    strict_inrepo_config: bool = False,
    project_only: bool = False,
) -> Config:
    """Load and parse the layered project config.

    Merges these tiers (highest precedence wins):

    1. ``~/.<project>/config.yaml`` (machine-local; ``path``) -- per-machine,
       per-repo overrides and machine paths. **Optional**: a repo designed for
       this system carries its settings in-repo and needs no machine-local
       file; machine-local config is the adapter that makes *foreign* repos
       compatible.
    1b. **Knowledge overlay (E1e, #947)** -- for a **stateless harness** bound to
       a knowledge repo, the knowledge repo's ``config.yaml`` contributes portable
       **operator-preference** keys (``copilot_profiles``/``headless``/
       ``auto_fast_forward``/``agendas``) as a tier BETWEEN the in-repo base and
       machine-local, so those prefs can be versioned in the knowledge repo while
       machine-local stays minimal. Machine-specifics + the binding never graft;
       ``{}`` (no effect) for a normal repo.
    2. ``<anchor>/.copilot-extensions/agent-worktrees/config.yaml`` (in-repo;
       the repo's own committed config -- the base for its settings), with
       legacy fallback to ``<anchor>/.agent-worktrees/config.yaml`` and
       ``<anchor>/.agent-worktrees.yaml`` plus an explicit marketplace overlay
       at
       ``<anchor>/.copilot-extensions/agent-worktrees/marketplaces/<marketplace-id>/config.yaml``.
    3. ``~/.agent-worktrees/config.yaml`` (global; machine-wide defaults).

    Top-level fields (``srcroot``/``machine``/``platform``/``copilot_profiles``
    /``headless``/``auto_fast_forward``/``agendas``) resolve machine-local > global >
    detected -- with the knowledge overlay inserted just under machine-local for
    the portable operator-preference keys only. Per-repo settings merge in-repo
    flat settings < machine-local ``repos.<name>`` block (the global tier carries
    no per-repo settings). Anchors come from the machine-local file or, when
    absent, from ``~/.agent-worktrees/repos.yaml``.

    Args:
        path: Machine-local config path. Uses the default if None.
        include_control_plane_related_pr: Include foreign-repo PR overlays from
            active harness plugins. Related-index bootstrap disables this to
            avoid resolving the same active-plugin corpus twice.
        include_knowledge_preferences: Load portable knowledge-repo preferences.
            Disable only for readers that do not consume launch preferences.
        project: Explicit project identity. When supplied, it overrides legacy
            machine/global ``repo_name`` values for this load.
        _machine_binding: Internal per-load provenance capture; never a YAML
            setting and never persisted.
        strict_inrepo_config: Refuse malformed or duplicate YAML policy sources for finite
            selected-owner reads; ordinary callers retain fail-soft loading.
        project_only: Resolve only the selected project's repository configuration.

    Returns:
        Parsed Config object.

    Raises:
        ValueError: If no repo can be resolved (no machine-local repos and no
            registry anchor for the active project).
    """
    config_acquisition.full_load_started()
    if path is None:
        path = default_config_path()
    strict_sources: config_acquisition.StrictOptions = {"strict": True} if strict_inrepo_config else {}

    global_raw, machine_raw = _machine_config_layers(
        path, project=project, strict=strict_inrepo_config,
    )

    from .config_sources import knowledge_binding_value
    knowledge_repo = knowledge_binding_value(machine_raw, global_raw)

    # Resolved top-level fields: machine-local > global > detected.
    platform = (
        machine_raw.get("platform")
        or global_raw.get("platform")
        or detect_platform()
    )
    from .machine_identity import configured_machine_binding
    configured_machine = configured_machine_binding(machine_raw, global_raw, _machine_binding)
    machine = configured_machine or detect_machine()
    srcroot = machine_raw.get("srcroot") or global_raw.get("srcroot") or ""

    # Active project / default repo name.
    repo_name = (
        project
        or machine_raw.get("repo_name")
        or global_raw.get("repo_name")
        or _project_name_safe()
    )

    # A named binding selects portable repository-tier preferences, independent
    # of the launch repo's protected personal-state write policy.
    knowledge_raw = config_acquisition.knowledge_call(
        _load_knowledge_overlay_config, _KNOWLEDGE_OVERLAY_OWNER,
        machine_raw, global_raw, repo_name, platform
    ) if include_knowledge_preferences else {}

    machine_repos = machine_raw.get("repos") or {}
    if not isinstance(machine_repos, dict):
        machine_repos = {}

    # Control-plane related.yaml (+ ``<repo>-harness`` plugin) ``pr:`` overlays,
    # computed once: a checked-in control-plane view of how to land PRs in a
    # FOREIGN repo, layered per-repo below. Fail-safe -> ``{}``.
    from .pr_related_binding import control_plane_pr_map
    cp_related_pr = cast(Callable[[], dict[str, dict[str, Any]]], control_plane_pr_map)() if include_control_plane_related_pr else {}

    # Build the set of repos to resolve: those named in the machine-local file,
    # plus the active project (so a convention-adopted repo with no
    # machine-local block still loads, with its anchor from the registry).
    names = [] if project_only else [n for n in machine_repos if isinstance(machine_repos[n], dict)]
    if repo_name and repo_name not in names:
        names.append(repo_name)

    repos: dict[str, RepoConfig] = {}
    checkout_free_pr: dict[str, PRConfig] = {}
    inrepo_profile_assignments: dict[str, Any] = {}
    inrepo_preferences: dict[str, Any] = {}
    for name in names:
        machine_repo = machine_repos.get(name) or {}
        if not isinstance(machine_repo, dict):
            machine_repo = {}

        anchor = machine_repo.get("anchor") or _resolve_anchor_from_registry(
            name, platform, **strict_sources,
        )
        if not anchor:
            from .pr_related_binding import remember_checkout_free_pr
            remember = cast(
                Callable[[dict[str, PRConfig], str, dict[str, Any], dict[str, Any]], None],
                remember_checkout_free_pr,
            )
            remember(checkout_free_pr, name, machine_repo, cp_related_pr.get(name, {}))
            continue

        worktree_root = machine_repo.get("worktree_root") or derive_worktree_root(
            anchor
        )

        # Tier 2: the repo's own in-repo flat settings (base for repo settings).
        inrepo_settings = _load_inrepo_config(anchor, strict=True) if strict_inrepo_config else _load_inrepo_config(anchor)
        inrepo_preferences[name] = inrepo_settings
        inrepo_profile_assignments[name] = inrepo_settings.get(
            "profile_assignment"
        )

        # NEW tier (between in-repo and machine-local): a control-plane-supplied
        # ``pr:`` overlay for this FOREIGN repo (from the control plane's
        # ``related.yaml`` or a ``<repo>-harness`` plugin). Lets the checked-in
        # control-plane view drive the repo's PR workflow without committing
        # harness config into it. A machine-local ``repos.<name>.pr`` still wins.
        base_settings = inrepo_settings
        cp_pr = cp_related_pr.get(name)
        if cp_pr:
            base_settings = _deep_merge(base_settings, {"pr": cp_pr})

        # Merge per-repo settings: in-repo base < control-plane related pr <
        # machine-local override. (The global tier carries only machine-wide
        # top-level defaults -- srcroot/machine/platform/profiles -- never
        # per-repo settings.)
        merged = _deep_merge(base_settings, machine_repo)

        # Fall back to the registries for adoption facts that _build_repo_config
        # would otherwise read ONLY from the overlay/in-repo (default_branch,
        # base_repo). This lets a machine-local overlay stay minimal -- it need
        # not restate a value the registry already owns. Overlay/in-repo still
        # win (setdefault only fills absent keys). ``repos doctor`` flags an
        # overlay that redundantly restates these.
        for _k, _v in _resolve_adoption_defaults_from_registry(
            name, platform
        ).items():
            merged.setdefault(_k, _v)

        repos[name] = _build_repo_config(merged, anchor, str(worktree_root))

    if not repos:
        raise ProjectNotRegisteredError(
            f"No repo could be resolved for project {repo_name or '?'!r}.\n"
            f"Checked machine-local config ({path}) and the repos registry "
            f"({registry_paths.registry_path('repos.yaml', legacy_root=legacy_install_dir())}).\n"
            "Run the installer / register the repo first:\n"
            "  pwsh -File <repo>/plugins/agent-worktrees/scripts/install.ps1 install"
        )

    base_preferences = inrepo_preferences.get(repo_name, {})
    from .config_sources import ordinary_preference_values

    ordinary = ordinary_preference_values(
        base_preferences, knowledge_raw, global_raw, machine_raw,
        machine_repos.get(repo_name) or {},
    )

    # Profile pools retain their native atomic-list semantics.
    profiles_raw = ordinary.get("copilot_profiles", [])
    parsed_profiles = _parse_profiles(profiles_raw or [])

    # Profile assignment has a deliberate trust-aware merge rather than the
    # ordinary "highest value wins" top-level merge. User-owned layers may arm
    # and define the pool; committed repository config may only provide a
    # default-off template or intersect an already user-owned pool/lanes.
    user_assignment_raw: Any = {}
    for source in (
        knowledge_raw,
        global_raw,
        machine_raw,
        machine_repos.get(repo_name) if isinstance(machine_repos, dict) else {},
    ):
        if not isinstance(source, dict) or "profile_assignment" not in source:
            continue
        candidate = source.get("profile_assignment")
        if isinstance(user_assignment_raw, dict) and isinstance(candidate, dict):
            user_assignment_raw = _deep_merge(user_assignment_raw, candidate)
        else:
            user_assignment_raw = candidate
    repository_assignment_raw = inrepo_profile_assignments.get(repo_name)

    config = Config(
        configured_machine=configured_machine or None,
        srcroot=srcroot,
        machine=machine,
        platform=platform,
        repo_name=repo_name,
        repos=repos,
        checkout_free_pr=checkout_free_pr,
        knowledge_repo=knowledge_repo,
        knowledge_preferences=machine_raw.get("knowledge_preferences", global_raw.get("knowledge_preferences")),
        copilot_profiles=parsed_profiles,
        profile_assignment=_parse_profile_assignment(
            user_assignment_raw,
            repository_assignment_raw,
            parsed_profiles,
        ),
        headless=bool(ordinary.get("headless", False)),
        auto_fast_forward=bool(ordinary.get("auto_fast_forward", True)),
        agenda_default=parse_agenda_default(ordinary.get("agendas")),
        default_copilot_account=str(
            machine_raw.get(
                "default_copilot_account",
                global_raw.get("default_copilot_account", ""),
            )
            or ""
        ),
        copilot_identity_switch_enabled=bool(machine_raw.get("copilot_identity_switch_enabled", global_raw.get("copilot_identity_switch_enabled", False))),
        update_parallelism=parse_update_parallelism(
            machine_raw.get("update_parallelism", global_raw.get("update_parallelism")),
        ),
    )
    config = config_acquisition.owner_call(
        config_acquisition.execution_config, config_acquisition.EXECUTION_CONFIG_OWNER,
        config, configured_machine, machine_raw, global_raw, source="execution-machine",
    )
    from .config_sources import apply_scoped_preferences, compose_ordinary_preferences

    scoped = compose_ordinary_preferences(
        config, base_preferences, knowledge_raw, global_raw, machine_raw,
        machine_repos.get(repo_name) or {},
        global_path=global_config_path(), local_path=path,
    ) if include_knowledge_preferences else None
    return apply_scoped_preferences(config, scoped)


def load_config(
    path: Path | None = None,
    *,
    include_control_plane_related_pr: bool = True,
    include_knowledge_preferences: bool = True,
    project: str | None = None,
    strict_inrepo_config: bool = False,
    project_only: bool = False,
) -> Config:
    """Load config; memoized inside ``cached_load_config_scope()`` (see
    :mod:`agent_worktrees.config_cache`), else identical to the unwrapped loader."""
    with inrepo_config_source.resolution_budget(reuse_snapshots=True):
        return memoize_in_scope(
            _load_config_uncached, path,
            include_control_plane_related_pr=include_control_plane_related_pr,
            include_knowledge_preferences=include_knowledge_preferences,
            project=project,
            **({"strict_inrepo_config": True} if strict_inrepo_config else {}),
            **({"project_only": True} if project_only else {}),
        )


def load_project_config(
    name: str, *, include_control_plane_related_pr: bool = True,
    strict_inrepo_config: bool = False, project_only: bool = False,
) -> Config:
    """Load one project's layered config without inheriting caller identity.

    The control-plane reader disables ``include_control_plane_related_pr`` to
    avoid recursively grafting its own related policies.
    """
    previous = active_project()
    set_active_project(name)
    try:
        return load_config(
            project_dir(name) / "config.yaml",
            project=name,
            include_control_plane_related_pr=include_control_plane_related_pr,
            **({"strict_inrepo_config": True} if strict_inrepo_config else {}),
            **({"project_only": True} if project_only else {}),
        )
    finally:
        set_active_project(previous)


def _load_yaml_safe(path: Path, *, strict: bool = False) -> dict[str, Any]:
    """Load a YAML file into a dict, returning ``{}`` on any problem.

    Never raises: config loading is on the critical path of every command, so a
    missing, empty, or malformed file degrades to an empty mapping rather than
    breaking the whole CLI.
    """
    options: config_acquisition.StrictOptions = {"strict": True} if strict else {}
    return config_acquisition.yaml_value(path, **options)


def _load_inrepo_config(anchor: str, *, strict: bool = False) -> dict[str, Any]:
    """Return the repo's in-repo flat settings dict, or ``{}``.

    Prefers the config as **committed** on the resolved default branch
    (:mod:`inrepo_config_source`) over the anchor's working tree -- a stale
    or wrong local checkout can never shadow the real settings -- falling
    back to disk (dir form, legacy dir form, legacy single file) only when
    that resolves nothing (no remote/fetch/non-git). A marketplace overlay
    still deep-merges on top either way. Never raises.
    """
    root = Path(anchor)
    rel_candidates = (
        inrepo_config_path(Path()),
        legacy_inrepo_config_path(Path()),
        Path(INREPO_CONFIG_FILENAME),
    )

    merged = inrepo_config_source.load_config_base(root, rel_candidates, strict=strict)

    context = cast(
        Callable[..., dict[str, Any] | None], registry_paths.installation_context_call,
    )(registry_paths.installation_context)
    marketplace_id = (
        str(context.get("marketplaceId", "")).strip()
        if isinstance(context, dict)
        else ""
    )
    if marketplace_id:
        overlay_path = (
            root
            / MARKETPLACE_OVERLAYS_DIR
            / marketplace_id
            / GLOBAL_CONFIG_FILENAME
        )
        if config_acquisition.source_exists(overlay_path, "marketplace-config", **({"strict": True} if strict else {})):
            merged = _deep_merge(merged, inrepo_config_source.load_config_file(overlay_path, strict=strict))
    return merged


def _load_config_d(
    config_d: Path,
    *,
    project_name: str = "",
    warn: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Deep-merge validated active entries from a ``config.d`` registry.

    A drop-in lets a service register machine-local config without editing the
    shared ``config.yaml`` (e.g. the vault registering
    ``session_env.SUDO_ASKPASS``). Files merge in lexical order (later names win
    among drop-ins); the caller layers the result UNDER ``config.yaml``.

    Direct YAML is operator-owned. Managed plugins use attributed JSON pointers
    to YAML contained by their current identity-verified root. Every entry is an
    independent fault boundary and uncertainty retains only its last-known
    contribution.
    """
    options: config_acquisition.StrictOptions = {"strict": True} if strict else {}
    return config_acquisition.dropin_value(config_d, project_name=project_name, warn=warn, **options)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` deep-merged with ``override`` (override wins).

    Nested dicts merge recursively; every other value (scalars, lists) is
    replaced wholesale by ``override``. Inputs are not mutated.
    """
    result: dict[str, Any] = dict(base)
    for key, ov in override.items():
        bv = result.get(key)
        if isinstance(bv, dict) and isinstance(ov, dict):
            result[key] = _deep_merge(bv, ov)
        else:
            result[key] = ov
    return result


def _project_name_safe() -> str:
    """Return the active project name, or ``""`` if none is resolved.

    Unlike :func:`project_name`, never raises -- used where an absent project is
    a tolerable condition (e.g. tests that pass an explicit config).
    """
    try:
        return project_name()
    except Exception:
        return ""


def _resolve_anchor_from_registry(name: str, platform: str, *, strict: bool = False) -> str | None:
    """Return the anchor path for ``name`` from ``repos.yaml``, or None.

    Lets a convention-adopted repo load with no machine-local config: the
    machine-specific path comes from the registry, the settings from the
    repo's own in-repo config. Ordinary callers remain fail-soft; strict
    selected-owner reads refuse acquisition failures.
    """
    start = config_acquisition.registry_call_started()
    try:
        from . import repos as repos_mod

        registry = repos_mod.read_registry(**({"strict": True} if strict else {}))
        entry = registry.repos.get(name)
        if entry is None:
            return None
        return entry.local_path(platform) or None
    except Exception as exc:
        config_acquisition.registry_call_failed("repository-anchor-registry", exc)
        if strict:
            raise ValueError("repository anchor registry is unavailable") from None
        return None
    finally:
        config_acquisition.registry_call_finished(start, "repository-anchor-registry")


# E1e config.yaml knowledge overlay (#947): the portable operator-preference keys
# that graft from the bound knowledge repo's config.yaml. Deliberately NARROW --
# only machine-independent preferences. Machine-specifics (srcroot / machine /
# platform / repo_name), the machine-local binding (knowledge_repo), and per-repo
# ``repos.<name>`` blocks are intentionally EXCLUDED (a shared knowledge repo must
# not dictate a machine's paths, its own binding, or another repo's settings).
_KNOWLEDGE_OVERLAY_TOP_KEYS: tuple[str, ...] = (
    "copilot_profiles", "profile_assignment", "headless", "auto_fast_forward",
    "agendas",
)


_KNOWLEDGE_READ_OWNER = _load_inrepo_config
_KNOWLEDGE_ANCHOR_OWNER = _resolve_anchor_from_registry


@contextlib.contextmanager
def _config_owner_outcome(source: str, *, complete: bool = True) -> Iterator[None]:
    start = config_acquisition.registry_call_started()
    try:
        yield
    except Exception as exc:
        config_acquisition.failed(
            config_acquisition.current_observations(), source, source,
            f"{source}-failed", type(exc).__name__,
        )
    else:
        if complete:
            config_acquisition.owner_outcome(start, source)


def _load_knowledge_overlay_config(
    machine_raw: dict[str, Any], global_raw: dict[str, Any],
    repo_name: str, platform: str,
) -> dict[str, Any]:
    """The E1e config.yaml **knowledge overlay** tier (portable operator prefs).

    A bound project receives only ``_KNOWLEDGE_OVERLAY_TOP_KEYS`` at the
    repository tier. This legacy acquisition helper remains tolerant; scoped
    context acquisition separately refuses an unresolved explicit binding.
    A completed owner decision does not certify child acquisition:
    child failures remain uncertain, and reports are never reusable input data.
    """
    with _config_owner_outcome("knowledge-preferences"):
        from .config_sources import knowledge_binding_value

        knowledge_repo = knowledge_binding_value(machine_raw, global_raw).strip()
        if not knowledge_repo:
            return {}
        # Locate the selected launch source using its existing path registry.
        machine_repos = machine_raw.get("repos")
        launch_anchor = None
        if isinstance(machine_repos, dict):
            block = machine_repos.get(repo_name)
            if isinstance(block, dict):
                launch_anchor = block.get("anchor")
        launch_anchor = launch_anchor or config_acquisition.knowledge_call(
            _resolve_anchor_from_registry, _KNOWLEDGE_ANCHOR_OWNER, repo_name, platform,
        )
        if not launch_anchor:
            return {}
        config_acquisition.knowledge_call(
            _load_inrepo_config, _KNOWLEDGE_READ_OWNER, launch_anchor,
        )
        kpath = config_acquisition.knowledge_call(
            _resolve_anchor_from_registry, _KNOWLEDGE_ANCHOR_OWNER, knowledge_repo, platform,
        )
        if not kpath:
            return {}
        kcfg = config_acquisition.knowledge_call(
            _load_inrepo_config, _KNOWLEDGE_READ_OWNER, kpath,
        )
        return {k: kcfg[k] for k in _KNOWLEDGE_OVERLAY_TOP_KEYS if k in kcfg}
    return {}


_KNOWLEDGE_OVERLAY_OWNER = _load_knowledge_overlay_config


def _resolve_adoption_defaults_from_registry(
    name: str, platform: str
) -> dict[str, Any]:
    """Registry fallbacks for adoption facts ``load_config`` otherwise reads
    ONLY from the overlay/in-repo, so a minimal overlay need not restate them.

    * ``default_branch`` -- from ``repos.yaml`` (identity registry), else
      ``projects.yaml`` (adoption registry).
    * ``base_repo`` -- from ``projects.yaml`` (its authoritative home).

    Only keys with a usable registry value are returned; the caller fills them
    with ``setdefault`` so overlay/in-repo settings still win. Never raises.
    """
    from .config_adoption_defaults import resolve_adoption_defaults

    return resolve_adoption_defaults(name, platform)


def peek_base_repo(project: str | None = None) -> bool | None:
    """Read only the layers that can define ``base_repo``.

    This is the pre-Picker fast path: unlike :func:`load_config`, it never
    resolves knowledge overlays, related-repo PR policy, profiles, or other
    settings. ``None`` means the shallow read was inconclusive and the caller
    must fall back to the full loader.
    """
    try:
        machine_path = default_config_path()
        global_raw = _load_yaml_safe(global_config_path())
        machine_raw = _load_yaml_safe(machine_path)
        name = (
            project
            or machine_raw.get("repo_name")
            or global_raw.get("repo_name")
            or _project_name_safe()
        )
        if not name:
            return None
        dropins = _load_config_d(
            machine_path.parent / "config.d",
            project_name=str(name),
            warn=False,
        )
        if dropins:
            machine_raw = _deep_merge(dropins, machine_raw)
        platform_name = (
            machine_raw.get("platform")
            or global_raw.get("platform")
            or detect_platform()
        )
        machine_repos = machine_raw.get("repos") or {}
        machine_repo = (
            machine_repos.get(name) or {}
            if isinstance(machine_repos, dict)
            else {}
        )
        if not isinstance(machine_repo, dict):
            machine_repo = {}
        anchor = machine_repo.get("anchor") or _resolve_anchor_from_registry(
            name, platform_name
        )
        inrepo = _load_inrepo_config(anchor) if anchor else {}
        merged = _deep_merge(inrepo, machine_repo)
        for key, value in _resolve_adoption_defaults_from_registry(
            name, platform_name
        ).items():
            merged.setdefault(key, value)
        return bool(merged.get("base_repo", False))
    except Exception:
        return None


def _build_repo_config(
    data: dict[str, Any], anchor: str, worktree_root: str
) -> RepoConfig:
    """Build a RepoConfig from a merged repo-settings dict + resolved paths.

    ``data`` is the per-repo settings after the three-tier merge; ``anchor``
    and ``worktree_root`` are the machine paths (resolved separately, since
    they never come from the shared in-repo config).
    """
    from .config_sources import parse_plugin_profile
    launch: dict[str, list[str]] = {}
    for plat_key, cmd_list in (data.get("launch") or {}).items():
        if isinstance(cmd_list, list):
            launch[plat_key] = [str(c) for c in cmd_list]

    launch_recovery: dict[str, list[str]] = {}
    for plat_key, cmd_list in (data.get("launch_recovery") or {}).items():
        if isinstance(cmd_list, list):
            launch_recovery[plat_key] = [str(c) for c in cmd_list]

    copilot_path: dict[str, str] = {}
    for plat_key, executable in (data.get("copilot_path") or {}).items():
        if isinstance(executable, str) and executable.strip():
            copilot_path[plat_key] = executable.strip()

    setup_hook: dict[str, str] = {}
    for plat_key, hook_path in (data.get("setup_hook") or {}).items():
        if isinstance(hook_path, str) and hook_path.strip():
            setup_hook[plat_key] = hook_path.strip()

    env_script: dict[str, str] = {}
    for plat_key, script_path in (data.get("env_script") or {}).items():
        if isinstance(script_path, str) and script_path.strip():
            env_script[plat_key] = script_path.strip()

    session_path: dict[str, list[str]] = {}
    for plat_key, dir_list in (data.get("session_path") or {}).items():
        if isinstance(dir_list, list):
            session_path[plat_key] = [str(d) for d in dir_list]

    session_env: dict[str, str] = {}
    for env_key, env_val in (data.get("session_env") or {}).items():
        if isinstance(env_key, str) and env_key.strip():
            session_env[env_key.strip()] = str(env_val)

    raw_vpaths = data.get("validate_paths", [])
    validate_paths = (
        [str(p) for p in raw_vpaths] if isinstance(raw_vpaths, list) else []
    )

    validate_hook: dict[str, list[str]] = {}
    for plat_key, cmd_list in (data.get("validate_hook") or {}).items():
        if isinstance(cmd_list, list):
            validate_hook[plat_key] = [str(c) for c in cmd_list]

    update_controller: dict[str, str] = {}
    for plat_key, script_path in (data.get("update_controller") or {}).items():
        if isinstance(script_path, str) and script_path.strip():
            update_controller[plat_key] = script_path.strip()

    raw_spaths = data.get("service_paths", [])
    service_paths = (
        [str(p) for p in raw_spaths] if isinstance(raw_spaths, list) else []
    )

    raw_bootstrap = data.get("bootstrap_services", [])
    bootstrap_services = (
        [str(s) for s in raw_bootstrap] if isinstance(raw_bootstrap, list) else []
    )

    post_install_hook: dict[str, list[str]] = {}
    for plat_key, cmd_list in (data.get("post_install_hook") or {}).items():
        if isinstance(cmd_list, list):
            post_install_hook[plat_key] = [str(c) for c in cmd_list]

    require_application_readiness = data.get("require_application_readiness", False)
    if type(require_application_readiness) is not bool:
        raise ValueError("require_application_readiness must be a boolean")

    return RepoConfig(
        anchor=str(anchor),
        worktree_root=str(worktree_root or derive_worktree_root(anchor)),
        default_branch=data.get("default_branch", "master"),
        remote=data.get("remote", "origin"),
        launch=launch,
        launch_recovery=launch_recovery,
        copilot_path=copilot_path,
        setup_hook=setup_hook,
        env_script=env_script,
        session_path=session_path,
        session_env=session_env,
        validate_paths=validate_paths,
        validate_hook=validate_hook,
        update_controller=update_controller,
        service_paths=service_paths,
        bootstrap_services=bootstrap_services,
        post_install_hook=post_install_hook,
        pr=_parse_pr(data.get("pr")),
        codename=parse_codename(data.get("codename")),
        base_repo=bool(data.get("base_repo", False)),
        stateless=bool(data.get("stateless", False)),
        requires_external_state_root=bool(
            data.get("requires_external_state_root", False)
        ),
        require_application_readiness=require_application_readiness,
        compose_knowledge_plugins=bool(data.get("compose_knowledge_plugins", True)),
        copilot_plugin_profile=parse_plugin_profile(data.get("copilot_plugin_profile")),
        knowledge_only=bool(data.get("knowledge_only", False)),
    )


def _control_plane_related_pr_map(*, strict: bool = False) -> dict[str, dict[str, Any]]:
    """Map ``repo-name -> raw pr: block`` from the control plane's related index.

    A checked-in control-plane source may drive a FOREIGN repo's PR workflow --
    without committing harness config into that (often shared) repo -- by
    carrying a ``pr:`` block on the repo's entry in the control plane's
    ``related.yaml``, or via a ``<repo>-harness`` plugin that *contributes* a
    related entry. Both flow through the grafted related index, so this reads it
    once (installed-plugin contributions + the control-plane ``related.yaml``)
    and returns only the entries that carry a ``pr`` block.

    Fail-safe: it resolves the control-plane project without PR grafting, then
    uses the standard config-source seam to include its knowledge overlay. An
    unregistered control-plane anchor falls back to the original anchor-only
    behavior rather than inheriting the caller's active project. Any error
    degrades to the available anchors (or ``{}``) so the hot config path cannot
    be broken by control-plane discovery. ``load_config`` layers each block
    ABOVE the foreign repo's own in-repo ``pr`` and BELOW a machine-local
    ``repos.<name>.pr`` override.
    """
    config_acquisition.opaque_source("control-plane-related-pr")
    with _config_owner_outcome("control-plane-related-pr"):
        from . import related
        from . import repos
        from . import state_root

        strict_sources: config_acquisition.StrictOptions = {"strict": True} if strict else {}
        cp = related.find_control_plane_anchor()
        anchors: list[str | Path] = list(related.installed_plugin_related_anchors())
        if cp:
            cp_sources = []
            with _config_owner_outcome("control-plane-related-pr", complete=False):
                cp_key = related._anchor_key(cp)
                cp_project = next(
                    (
                        entry.name
                        for entry in repos.list_repos(**strict_sources)
                        if entry.local_path()
                        and related._anchor_key(cast(str, entry.local_path())) == cp_key
                    ),
                    None,
                )
                cp_sources = (
                    state_root.config_source_anchors(
                        load_project_config(
                            cp_project, include_control_plane_related_pr=False,
                            **({"strict_inrepo_config": True, "project_only": True} if strict else {}),
                        ),
                        base_anchor=cp,
                    )
                    if cp_project
                    else []
                )
            if cp_sources:
                anchors.extend(
                    (related.config_contribution_anchor(
                        source.anchor, source.origin,
                        state_repo=getattr(source, "state_repo", ""),
                        directory_form=True, source_tier=getattr(source, "tier", None),
                    ) if getattr(source, "directory_form", False) else related.config_contribution_anchor(
                        source.anchor, source.origin, state_repo=getattr(source, "state_repo", ""),
                    ))
                    for source in cp_sources
                    if source.anchor
                )
            else:
                anchors.append(
                    related.config_contribution_anchor(cp, "harness")
                )
        if not anchors:
            return {}
        rc = related.read_related_grafted(anchors, **strict_sources)
        return {
            name: entry.pr
            for name, entry in rc.related.items()
            if getattr(entry, "pr", None)
        }
    return {}


_CONTROL_PLANE_PR_OWNER = _control_plane_related_pr_map


def _parse_pr(raw: Any) -> PRConfig:
    """Parse the optional ``pr:`` block of a repo config into a PRConfig.

    Unknown or missing values fall back to PRConfig defaults (disabled).
    """
    if not isinstance(raw, dict):
        return PRConfig()
    required = bool(raw.get("required", False))
    # ``required`` implies ``enabled``: enforcing PRs only makes sense when
    # PR mode is on, so a lone ``required: true`` turns the mode on too.
    enabled = bool(raw.get("enabled", False)) or required

    labels = parse_string_tuple(raw.get("labels", ()))
    publication_origin = parse_origin(raw.get("publication_origin"))

    def _choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
        """Normalize a config enum to one of ``allowed`` (case-insensitive),
        falling back to ``default`` for a missing or unrecognized value."""
        s = str(value).strip().lower()
        return s if s in allowed else default

    def _source_attribution(value: Any) -> SourceAttribution:
        """Normalize ``pr.source_attribution`` to ``False``, ``True``, or
        the literal string ``"codename"`` -- anything else (any other
        string, including a quoted ``"true"``/``"1"``/``"yes"``, or a
        truthy non-bool YAML value like ``1``/``[1]``/a mapping) is rejected
        back to ``False``, never silently promoted to the full raw-marker
        mode. Only an actual YAML-native boolean ``true`` enables raw
        attribution."""
        if isinstance(value, str):
            return "codename" if value.strip().lower() == "codename" else False
        return value is True

    from .providers.shadow_only import parse_shadow_only_flag
    head_scheme = str(raw.get("head_scheme", "refspec")).strip().lower()
    if head_scheme not in ("snapshot", "refspec"):
        # A present-but-garbage value signals misconfiguration -- fall back to
        # the maximally-compatible scheme (snapshot needs no pre-push-hook
        # cooperation), NOT the refspec default, so a typo can't silently break
        # pushes in a repo whose hook isn't refspec-ready.
        head_scheme = "snapshot"
    return PRConfig(
        enabled=enabled,
        required=required,
        provider=str(raw.get("provider", "gitea")),
        repository=parse_repository(raw.get("repository", "")),
        strategy=str(raw.get("strategy", "keep-alive")),
        branch_prefix=str(raw.get("branch_prefix", "feature")),
        head_scheme=head_scheme,
        head_pattern=str(raw.get("head_pattern", "")),
        push_timeout_seconds=publication_deadline.validate(
            raw.get("push_timeout_seconds", getattr(publication_deadline, "DEFAULT_PUSH_TIMEOUT"))),
        api_base=str(raw.get("api_base", "")),
        token_env=str(raw.get("token_env", "")),
        token_command=str(raw.get("token_command", "")),
        labels=labels,
        publication_origin=publication_origin,
        auto_open=bool(raw.get("auto_open", False)),
        source_attribution=_source_attribution(raw.get("source_attribution", "codename")),
        source_attribution_configured=("source_attribution" in raw),
        required_body_sections=parse_string_tuple(raw.get("required_body_sections", ())),
        automerge_label=str(raw.get("automerge_label", "")).strip(),
        hold_labels=parse_string_tuple(raw.get("hold_labels", ())),
        wip_title_prefixes=parse_string_tuple(raw.get("wip_title_prefixes", ())),
        approval_required=bool(raw.get("approval_required", True)),
        allow_stale_approval=bool(raw.get("allow_stale_approval", False)),
        dismiss_stale_reviews=(
            bool(raw["dismiss_stale_reviews"])
            if raw.get("dismiss_stale_reviews") is not None else None
        ),
        squash=bool(raw.get("squash", True)),
        delete_source_branch=bool(raw.get("delete_source_branch", True)),
        bypass_policy=bool(raw.get("bypass_policy", False)),
        bypass_reason=str(raw.get("bypass_reason", "")),
        reviewer=str(raw.get("reviewer", "")).strip(),
        review_blocking=bool(raw.get("review_blocking", False)),
        review_latency_hint=str(raw.get("review_latency_hint", "")).strip(),
        self_approve=bool(raw.get("self_approve", False)),
        merge_actor=str(raw.get("merge_actor", "")).strip().lower(),
        conflict_retriggers_review=bool(raw.get("conflict_retriggers_review", True)),
        branch_update_strategy=_choice(
            raw.get("branch_update_strategy", "rebase"), ("rebase", "merge"),
            "rebase"),
        merge_strategy=_choice(
            raw.get("merge_strategy", "squash"), ("squash", "merge", "rebase"),
            "squash"),
        prefer_auto_merge=bool(raw.get("prefer_auto_merge", True)),
        roles=_parse_pr_roles(raw.get("roles")),
        fork=_parse_fork(raw.get("fork")),
        notes=str(raw.get("notes", "")).strip(),
        shadow_only=parse_shadow_only_flag(raw["shadow_only"]) if "shadow_only" in raw else False,
        observation=parse_observation(raw.get("observation")),
        publication_checks=parse_publication_checks(raw.get("publication_checks")),
    )


def _parse_fork(raw: Any) -> ForkConfig:
    """Parse an optional ``pr.fork`` (or ``pr.roles.<role>.fork``) block."""
    if not isinstance(raw, dict):
        return ForkConfig()
    return ForkConfig(
        enabled=bool(raw.get("enabled", False)),
        remote=str(raw.get("remote", "fork")).strip() or "fork",
        owner=str(raw.get("owner", "")).strip(),
    )


def _parse_pr_roles(raw: Any) -> dict[str, PRRoleOverride]:
    """Parse the optional ``pr.roles`` map into ``{role: PRRoleOverride}``.

    Unknown role keys (not in ``GITHUB_ROLE_LEVELS``) are dropped rather than
    raising -- a typo'd role name should degrade to "no override for anyone
    matching it", not break config loading for the whole repo.
    """
    if not isinstance(raw, dict):
        return {}
    result: dict[str, PRRoleOverride] = {}
    for role, block in raw.items():
        role_key = str(role).strip().lower()
        if role_key not in GITHUB_ROLE_LEVELS or not isinstance(block, dict):
            continue
        fork_raw = block.get("fork")
        result[role_key] = PRRoleOverride(
            reviewer=(str(block["reviewer"]).strip()
                      if "reviewer" in block else None),
            review_blocking=(bool(block["review_blocking"])
                              if "review_blocking" in block else None),
            self_approve=(bool(block["self_approve"])
                          if "self_approve" in block else None),
            merge_actor=(str(block["merge_actor"]).strip().lower()
                         if "merge_actor" in block else None),
            fork=(_parse_fork(fork_raw) if fork_raw is not None else None),
        )
    return result


def resolve_role_pr_config(prcfg: PRConfig, role: str | None) -> PRConfig:
    """Layer ``prcfg.roles[role]`` (if any) onto the base ``PRConfig``.

    Pure and total: an unrecognized/``None``/unconfigured ``role`` returns
    ``prcfg`` unchanged (today's single-flow behavior). Only the fields the
    matching :class:`PRRoleOverride` actually sets (non-``None``) are
    replaced; everything else -- including ``fork`` when the override leaves
    it ``None`` -- is inherited from ``prcfg``.
    """
    if not role:
        return prcfg
    override = prcfg.roles.get(str(role).strip().lower())
    if override is None:
        return prcfg
    from dataclasses import replace

    changes: dict[str, Any] = {}
    if override.reviewer is not None:
        changes["reviewer"] = override.reviewer
    if override.review_blocking is not None:
        changes["review_blocking"] = override.review_blocking
    if override.self_approve is not None:
        changes["self_approve"] = override.self_approve
    if override.merge_actor is not None:
        changes["merge_actor"] = override.merge_actor
    if override.fork is not None:
        changes["fork"] = override.fork
    return replace(prcfg, **changes) if changes else prcfg


def _parse_profiles(raw_list: list[Any]) -> list[CopilotProfile]:
    """Parse and validate copilot_profiles from config YAML."""
    if not isinstance(raw_list, list):
        return []

    profiles: list[CopilotProfile] = []
    seen_names: set[str] = set()

    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        if not name or name in seen_names:
            continue
        seen_names.add(name)

        env: dict[str, str] = {}
        raw_env = entry.get("env", {})
        if isinstance(raw_env, dict):
            for k, v in raw_env.items():
                if _ENV_KEY_RE.match(str(k)):
                    env[str(k)] = str(v)

        raw_args = entry.get("copilot_args", [])
        copilot_args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []

        profiles.append(CopilotProfile(
            name=name,
            label=cast(str, entry.get("label", name)),
            env=env,
            copilot_args=copilot_args,
        ))

    return profiles


def _parse_profile_assignment(
    user_raw: Any,
    repository_raw: Any,
    profiles: list[CopilotProfile],
) -> ProfileAssignmentPolicy | None:
    """Resolve a trust-aware profile-assignment policy.

    The user-owned layers are the only authority for ``armed`` and the profile
    pool. Repository config may provide other defaults and may narrow the pool
    or eligible lanes, but it cannot add names the user did not already own.
    """
    if user_raw in (None, {}) and repository_raw in (None, {}):
        return None
    has_user_config = user_raw not in (None, {})
    has_repository_config = repository_raw not in (None, {})
    user = user_raw if isinstance(user_raw, dict) else {}
    repository = repository_raw if isinstance(repository_raw, dict) else {}
    armed = user.get("armed") is True
    user_errors: list[str] = []
    repository_errors: list[str] = []
    if has_user_config and not isinstance(user_raw, dict):
        user_errors.append("profile_assignment must be a mapping")
    if has_repository_config and not isinstance(repository_raw, dict):
        repository_errors.append(
            "repository profile_assignment must be a mapping"
        )
    if "armed" in user and not isinstance(user.get("armed"), bool):
        user_errors.append("profile_assignment.armed must be a boolean")

    name = str(user.get("name") or repository.get("name") or "").strip()
    if not name or not _ASSIGNMENT_NAME_RE.fullmatch(name):
        target = (
            user_errors
            if user.get("name") or not has_repository_config
            else repository_errors
        )
        target.append(
            "profile_assignment.name must be a non-empty identifier using "
            "letters, digits, '.', '_', or '-'"
        )
    repository_name = str(repository.get("name") or "").strip()
    if armed and repository_name and repository_name != name:
        repository_errors.append(
            "repository profile_assignment.name does not match the user-armed policy"
        )

    mode = str(user.get("mode") or repository.get("mode") or "").strip().lower()
    if mode != "balanced-random":
        target = (
            user_errors
            if user.get("mode") or not has_repository_config
            else repository_errors
        )
        target.append("profile_assignment.mode must be 'balanced-random'")

    raw_pool = user.get("profiles")
    pool: list[str] = []
    if isinstance(raw_pool, list):
        for item in raw_pool:
            value = str(item).strip()
            if value and value not in pool:
                pool.append(value)
    elif raw_pool is not None:
        user_errors.append("profile_assignment.profiles must be a list")
    if armed and not pool:
        user_errors.append(
            "an armed profile_assignment requires a non-empty user-owned profile pool"
        )

    repo_pool = repository.get("profiles")
    if repo_pool is not None:
        if isinstance(repo_pool, list):
            allowed = {str(item).strip() for item in repo_pool if str(item).strip()}
            pool = [name for name in pool if name in allowed]
        else:
            repository_errors.append(
                "repository profile_assignment.profiles must be a list"
            )
    if armed and not pool:
        repository_errors.append(
            "repository profile_assignment narrowing left no eligible user profiles"
        )

    available = {profile.name for profile in profiles}
    missing = [profile_name for profile_name in pool if profile_name not in available]
    if armed and missing:
        user_errors.append(
            "profile_assignment references undefined copilot_profiles: "
            + ", ".join(missing)
        )

    allowed_lanes = ("new", "handoff-cutover")
    raw_lanes = user.get("eligible_lanes", allowed_lanes)
    if isinstance(raw_lanes, list | tuple):
        lanes = [
            str(item).strip()
            for item in raw_lanes
            if str(item).strip() in allowed_lanes
        ]
    else:
        lanes = []
        user_errors.append("profile_assignment.eligible_lanes must be a list")
    repo_lanes = repository.get("eligible_lanes")
    if repo_lanes is not None:
        if isinstance(repo_lanes, list | tuple):
            allowed_by_repo = {
                str(item).strip()
                for item in repo_lanes
                if str(item).strip() in allowed_lanes
            }
            lanes = [lane for lane in lanes if lane in allowed_by_repo]
        else:
            repository_errors.append(
                "repository profile_assignment.eligible_lanes must be a list"
            )
    lanes = list(dict.fromkeys(lanes))
    if armed and not lanes:
        user_errors.append(
            "an armed profile_assignment has no eligible launch lanes"
        )

    label_value = user.get(
        "assignment_label", repository.get("assignment_label", "")
    )
    if label_value is not None and not isinstance(label_value, str):
        target = (
            user_errors
            if "assignment_label" in user
            else repository_errors
        )
        target.append("profile_assignment.assignment_label must be a string")
    assignment_label = str(label_value or "").strip()

    return ProfileAssignmentPolicy(
        name=name,
        mode=mode,
        armed=armed,
        profiles=tuple(pool),
        assignment_label=assignment_label,
        eligible_lanes=tuple(lanes),
        error="; ".join(dict.fromkeys(user_errors)),
        repository_error="; ".join(dict.fromkeys(repository_errors)),
    )


def derive_worktree_root(anchor: str | Path) -> str:
    """Default worktree root for an *anchor*: a sibling ``<anchor>.worktrees``
    directory.

    This mirrors the GitHub Copilot CLI's native ``--worktree`` / ``/worktree``
    layout (worktrees created as a ``<repo>.worktrees`` sibling of the repo),
    so worktrees created by agent-worktrees and by Copilot land in the same
    place and are mutually discoverable.  Used whenever a repo's config omits
    an explicit ``worktree_root`` (the field remains an optional override)."""
    return f"{str(anchor).rstrip('/').rstrip(chr(92))}.worktrees"


def tracking_dir(name: str | None = None) -> Path:
    """Return the worktree tracking directory path (per-project).

    ``name`` lets a caller that already has an explicit project/repo
    identifier (e.g. a ``Config.repo_name`` passed via ``--config``) resolve
    the right project's tracking directory instead of silently falling back
    to the ambient active project, which may differ (#4949 follow-up: a
    pre-merge safety lookup that silently missed another project's tracking
    record because it always resolved the ambient one).
    """
    return project_dir(name) / "worktrees"


def runtime_install_dir() -> Path:
    """Physical installation root, independently of the registry/data root."""
    environment = Path(sys.prefix).resolve()
    slot = environment.parent if environment.name == ".venv" else environment
    return slot.parent.parent if slot.parent.name == "versions" else install_dir()


def venv_python() -> Path:
    """Path to the active runtime slot's Python interpreter.

    Junction-free: resolve ``current-version`` -> ``last-known-good`` -> newest
    complete slot, matching the canonical hook/binstub resolver. The ``.venv``
    link is retired (#1106).
    """
    return resolve_venv_python(runtime_install_dir(), windows=sys.platform == "win32")
