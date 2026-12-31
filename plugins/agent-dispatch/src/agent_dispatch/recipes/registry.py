"""Loop recipes -- the packaged *shapes* of long-running agentic work.

A :class:`Recipe` is the goal-loop working contract specialized for a class of
work: a charter template (the prompt/goal handed to the worker), the domain
events it **suspends** on, and the **resolution** it drives toward. Rendering a
recipe with concrete parameters yields a :class:`RenderedRecipe` -- the fields of
an ordinary ``create`` call -- so a recipe is kickable ad-hoc as readily as it is
driven by a standing domain service.

The first-class archetypes:

* **reviewer** -- review a pull request under an explicit landing model: either
  own the merge (``land=self``) or hand feedback back to the author
  (``land=author``).
* **conflict-resolution** -- take the last mile of a PR an automated producer
  opened but nobody is driving: check out its branch, rebase the target in,
  resolve conflicts, force-push back over the same PR, answer review/build
  state, suspend/resume until it lands.
* **goal-driven** -- drive an arbitrary goal against one or more repos through one
  or more pull requests until met or abandoned.
* **worktree-audit** -- produce a bounded, independently verified private report
  for explicit candidates without changing their work or lifecycle.

Everything here is pure: no coordinator, no network, no worktree state. The CLI
(``agent-dispatch recipes ...``) turns a rendered recipe into a task.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from typing import Any

from ..identity import canonical_reviewer_target
from . import worktree_audit


class RecipeError(RuntimeError):
    """Base class for recipe problems (unknown recipe, missing parameters)."""


class UnknownRecipe(RecipeError):
    """Requested a recipe name that is not registered."""


@dataclass(frozen=True)
class RecipeParam:
    """One parameter a recipe accepts."""

    name: str
    description: str
    required: bool = True
    default: str | None = None


@dataclass(frozen=True)
class Recipe:
    """A packaged loop archetype.

    Templates are ``str.format``-style with ``{param}`` placeholders drawn from
    the recipe's declared ``params``. ``requires`` are hard capability/identity
    tokens stamped onto the created task; ``labels`` are free-form (the recipe's
    own ``recipe:<name>`` label is added automatically at render time).
    """

    name: str
    summary: str
    params: tuple[RecipeParam, ...]
    title_template: str
    goal_template: str
    done_criteria: str
    charter_template: str
    suspend_on: tuple[str, ...]
    resolution: str
    requires: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    require_verification: bool | None = None

    def required_params(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.params if p.required)


@dataclass(frozen=True)
class RenderedRecipe:
    """A recipe rendered with concrete parameters -- ready to become a task.

    The field set intentionally mirrors the ``create`` command's inputs so a
    rendered recipe drops straight into the ad-hoc carve (and optional spawn).
    """

    recipe: str
    title: str
    goal: str
    done_criteria: str
    prompt: str
    suspend_on: tuple[str, ...]
    resolution: str
    requires: tuple[str, ...]
    labels: tuple[str, ...]
    require_verification: bool | None = None
    params: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe": self.recipe,
            "title": self.title,
            "goal": self.goal,
            "done_criteria": self.done_criteria,
            "prompt": self.prompt,
            "suspend_on": list(self.suspend_on),
            "resolution": self.resolution,
            "requires": list(self.requires),
            "labels": list(self.labels),
            "require_verification": self.require_verification,
            "params": dict(self.params),
        }


# ---- Shared charter language ------------------------------------------------
#
# Every recipe's charter reaffirms the two safety invariants the vision binds
# (drive-the-worktree-to-resolution, no-overlapping-live-workers) so a worker
# embodied from a recipe carries them even in the ad-hoc, no-service path.

_RESOLUTION_CLAUSE = (
    "When you finish -- whether the work landed or you are abandoning it -- drive "
    "your worktree to a clean, resolved state: a merged change, or a workspace "
    "reset to its base branch so nothing is left half-done. If you abandon, say "
    "why and reconcile the source (the change/issue you were sent for) so nothing "
    "downstream believes the work landed. You can do this with "
    "`agent-dispatch resolve --outcome landed|abandoned` (add `--execute` to "
    "perform the unwind). Report what you ultimately did."
)

_SUSPEND_CLAUSE = (
    "You may reach a natural checkpoint where you are waiting on something outside "
    "your control (an update to the change, a review, a build). At such a point, "
    "hand the wait to the layer with `agent-dispatch run --detach --resume "
    "<your-worktree> --task <this-task-id> -- <blocking-wait-command>`. Always "
    "pass `--task` here: it atomically suspends this task the moment the detached "
    "waiter is confirmed live, so status stops implying you're still actively "
    "working it (do not also call `agent-dispatch suspend` separately -- that step "
    "is now folded into `run --detach`). A cheap waiter then owns the wait and "
    "resumes you -- with your context intact -- when the world moves."
)

_EXTERNAL_AUTHOR_CLAUSE = (
    "By default, owning landing never means replacing the author's own contribution with a "
    "competing pull request under your own identity -- not even a 'repair patch' "
    "explicitly marked not to merge independently -- even when their fork or "
    "branch is temporarily unreachable. If you cannot push directly to the "
    "author's branch, leave specific, actionable review feedback and record the "
    "blocking condition (the exact URL and head SHA) as a comment on the pull "
    "request itself; do not open a second PR that repairs, patches, or "
    "supersedes it. Prefer cooperative handling when the other contributor also "
    "runs an agentic workflow: address feedback to that contributor's own "
    "process so it can land the change on its own schedule, rather than acting "
    "unilaterally. Escalate with a steering card if landing genuinely requires "
    "access this identity does not have. "
    "Exception: a Maintainer may follow a direct operator instruction naming the "
    "source PR and requesting its replacement, supersession, or closure. For a "
    "reviewer this requires land=self; land=author remains feedback-only. Preserve "
    "the original contributor's attribution, link the source PR in the replacement, "
    "and keep it open until the replacement passes required review and checks and "
    "merges, unless the operator directs another order. Then close only the named "
    "source PR with an explanation. This exception does not bypass repository "
    "permissions, review, checks, or merge gates."
)

_STAGNATION_CLAUSE = (
    "If you find yourself resuming repeatedly with no real forward movement -- "
    "the same unresolved external state each time, nothing new to reply to, no "
    "operator answer -- do not keep silently re-suspending indefinitely. After a "
    "small number of such non-productive cycles (roughly 3-5), stop and set a "
    "durable steering card summarizing exactly what's blocking you and what "
    "decision you need, with `--request-input` so the task is correctly marked "
    "`awaiting_steer` (a card without a `--request-input` form never blocks the "
    "task, so it silently drops out of Blocked-queue tracking -- this is "
    "REQUIRED, not optional). If you already carded this exact blocker and a "
    "later wake finds nothing has changed, re-affirm it (re-run "
    "`agent-dispatch card set` with the same content) rather than assuming the "
    "operator still sees your original ask -- restate the situation and how "
    "long it has now persisted so a delayed operator glance gets the current "
    "picture, not a stale one."
)

#: Public aliases for the shared charter clauses above, for a caller outside
#: this module that wants the same standing-conduct prose without
#: duplicating it (e.g. a registrar global recipe's static `pool.body.charter`
#: -- see ``registrar_recipes.py``'s ``GLOBAL_RECIPES``). The underscore-
#: prefixed names stay the internal spelling this module's own recipe
#: definitions below use; these aliases are the intentional public surface.
RESOLUTION_CLAUSE = _RESOLUTION_CLAUSE
SUSPEND_CLAUSE = _SUSPEND_CLAUSE
EXTERNAL_AUTHOR_CLAUSE = _EXTERNAL_AUTHOR_CLAUSE
STAGNATION_CLAUSE = _STAGNATION_CLAUSE


REGISTRY: dict[str, Recipe] = {}


def _register(recipe: Recipe) -> Recipe:
    REGISTRY[recipe.name] = recipe
    return recipe


_register(
    Recipe(
        name="reviewer",
        summary="Drive a pull request to a merged-or-abandoned resolution.",
        params=(
            RecipeParam("repo", "target repo 'owner/name' (or lane) of the change"),
            RecipeParam("pr", "pull-request number/identifier to review"),
            RecipeParam(
                "base", "base branch the change targets", required=False,
                default="the default branch",
            ),
            RecipeParam(
                "land", "who owns landing: 'self' or 'author'", required=False,
                default="self",
            ),
        ),
        title_template="review {repo}#{pr} to resolution",
        goal_template="Review pull request {repo}#{pr} under the {land} landing model.",
        done_criteria=(
            "For land=self, the pull request is merged or closed/abandoned with the "
            "reason recorded. For land=author, the review verdict and actionable "
            "feedback are posted and recorded; then suspend for author response, and "
            "complete only when the change is merged, superseded/closed, or explicitly "
            "expired/abandoned after the configured non-response policy."
        ),
        charter_template=(
            "You are reviewing pull request {repo}#{pr} (base {base}) under "
            "`land={land}`. Work with the full target-repo source (a local checkout, "
            "container, or codespace) and "
            "act through the repo's own review/merge tools.\n\n"
            "Loop: read the change and post specific feedback or approve. Under "
            "`land=self`, drive it toward merge and take ownership of landing when "
            "ready. Under `land=author`, the author owns updates and landing: record "
            "the delivered verdict, suspend without holding worker capacity, and "
            "resume only when the change updates or the non-response policy expires. "
            "Never merge on the author's behalf in that model. " + _SUSPEND_CLAUSE
            + " When the change updates, resume and re-review only what moved.\n\n"
            + _EXTERNAL_AUTHOR_CLAUSE + "\n\n"
            + _STAGNATION_CLAUSE + "\n\n"
            + _RESOLUTION_CLAUSE
        ),
        suspend_on=("change-updated", "review-posted"),
        resolution="review-delivered-or-pull-request-resolved",
        requires=(),
        labels=("kind:review",),
    )
)

_register(
    Recipe(
        name="conflict-resolution",
        summary=(
            "Drive a producer-opened PR the last mile: check out, rebase, "
            "resolve conflicts, force-push back over the same PR, land."
        ),
        params=(
            RecipeParam("repo", "target repo 'owner/name' (or lane) of the change"),
            RecipeParam("pr", "pull-request number/identifier that is stuck"),
            RecipeParam(
                "base", "base branch to rebase onto", required=False,
                default="the default branch",
            ),
        ),
        title_template="unstick {repo}#{pr}",
        goal_template="Take {repo}#{pr} the last mile to a mergeable, merged state.",
        done_criteria=(
            "The change is rebased clean, its review/build state is satisfied, and it "
            "is merged -- or it is abandoned with the blocker recorded."
        ),
        charter_template=(
            "Pull request {repo}#{pr} was opened by an automated producer and is now "
            "stuck: it has merge conflicts against {base} and nobody is driving it. "
            "Take the last mile to a mergeable state -- check out its branch into a "
            "local worktree, rebase (or merge) {base} in, resolve the conflicts, and "
            "**force-push the resolved branch back over the PR head** so the same PR "
            "updates in place -- never open a second PR. Then answer its review and "
            "build state.\n\n" + _SUSPEND_CLAUSE + " Resume on the next "
            "review/build/update and iterate until it lands.\n\n"
            "Stay within the intent of the existing change -- you are unblocking it, not "
            "redesigning it.\n\n" + _STAGNATION_CLAUSE + "\n\n" + _RESOLUTION_CLAUSE
        ),
        suspend_on=("change-updated", "build-updated", "review-posted"),
        resolution="pull-request-merged-or-abandoned",
        requires=(),
        labels=("kind:conflict-resolution",),
    )
)

_register(
    Recipe(
        name="goal-driven",
        summary="Drive an arbitrary goal against one or more repos through PRs.",
        params=(
            RecipeParam("goal", "the objective to pursue"),
            RecipeParam(
                "repos", "target repo(s) the work lands in", required=False,
                default="the appropriate target repo(s)",
            ),
        ),
        title_template="drive: {goal}",
        goal_template="{goal}",
        done_criteria=(
            "The stated goal is met and its change(s) are merged, or the goal is "
            "abandoned with the reason recorded."
        ),
        charter_template=(
            "Goal: {goal}\n\n"
            "Drive this to completion against {repos} through one or more pull "
            "requests, handling conflicts and review feedback as they arise. Stay "
            "within the bounds of the goal -- do not expand scope.\n\n"
            + _SUSPEND_CLAUSE + " Resume when a change you opened moves.\n\n"
            + _STAGNATION_CLAUSE + "\n\n"
            + _RESOLUTION_CLAUSE
        ),
        suspend_on=("change-updated", "review-posted"),
        resolution="goal-met-or-abandoned",
        requires=(),
        labels=("kind:goal",),
    )
)
_register(
    Recipe(
        name=worktree_audit.NAME,
        summary="Audit explicit local worktree conclusions; report only, never clean up.",
        params=(
            RecipeParam("scope", "exact registered local project name"),
            RecipeParam("candidates", "comma-list or JSON array of 1-5 approved exact worktree IDs"),
            RecipeParam("report_dir", "approved absolute private report directory"),
            RecipeParam("budget_minutes", "approved time budget, 1-30 minutes"),
        ),
        title_template="audit worktree conclusions in {scope}",
        goal_template="Produce a bounded report for {scope}, candidates {candidates}; no candidate mutations.",
        done_criteria=(
            "Every requested candidate has an evidence-backed receipt or an explicit "
            "hold/not-reviewed reason; the private report passes check-report and "
            "is submitted for independent verification. No candidate is mutated."
        ),
        charter_template=(
            "Scope: {scope}\nCandidates: {candidates}\n"
            "Private report directory: {report_dir}\nBudget minutes: {budget_minutes}\n\n"
            + worktree_audit.CHARTER
        ),
        suspend_on=(),
        resolution="report-submitted-for-independent-verification",
        labels=("kind:worktree-audit", "mode:report-only"),
        require_verification=True,
    ),
)


_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def list_recipes() -> list[Recipe]:
    """All registered recipes, ordered by name."""
    return [REGISTRY[name] for name in sorted(REGISTRY)]


def get_recipe(name: str) -> Recipe:
    """Look up a recipe by name, or raise :class:`UnknownRecipe`."""
    try:
        return REGISTRY[name]
    except KeyError:
        known = ", ".join(sorted(REGISTRY)) or "(none)"
        raise UnknownRecipe(f"unknown recipe {name!r}; known: {known}") from None


def _fill(template: str, values: dict[str, str]) -> str:
    """``str.format``-style fill that leaves an unknown ``{placeholder}`` intact
    rather than raising -- required params are validated separately, and prose in
    a charter may legitimately contain braces."""

    class _Safe(dict[str, str]):
        def __missing__(self, key: str) -> str:  # pragma: no cover - via format_map
            return "{" + key + "}"

    return string.Formatter().vformat(template, (), _Safe(values))


def render_recipe(name: str, params: dict[str, str]) -> RenderedRecipe:
    """Render ``name`` with ``params`` into a :class:`RenderedRecipe`.

    Applies declared defaults, then validates that every required parameter is
    present (raising :class:`RecipeError` listing the missing ones). Unknown
    parameters are ignored (forward-compatible).
    """
    recipe = get_recipe(name)

    values: dict[str, str] = {}
    for p in recipe.params:
        if p.default is not None:
            values[p.name] = p.default
    values.update({k: str(v) for k, v in params.items() if v is not None})

    missing = [p.name for p in recipe.params if p.required and not values.get(p.name)]
    if missing:
        raise RecipeError(
            f"recipe {name!r} is missing required parameter(s): {', '.join(missing)}"
        )
    if recipe.name == "reviewer" and values["land"] not in {"self", "author"}:
        raise RecipeError(
            "recipe 'reviewer' parameter 'land' must be 'self' or 'author'"
        )
    if recipe.name == worktree_audit.NAME:
        try:
            worktree_audit.validate_params(values)
        except (ValueError, TypeError) as exc:
            raise RecipeError(f"recipe {worktree_audit.NAME!r}: {exc}") from exc

    extra_labels: tuple[str, ...] = ()
    resolution = recipe.resolution
    if recipe.name == "reviewer":
        land = values["land"]
        extra_labels = (f"landing:{land}", f"resolution:reviewer-{land}")
        resolution = (
            "pull-request-merged-or-abandoned"
            if land == "self"
            else "review-delivered-then-author-resolved-or-expired"
        )
    labels = tuple(
        dict.fromkeys((f"recipe:{recipe.name}", *recipe.labels, *extra_labels))
    )
    return RenderedRecipe(
        recipe=recipe.name,
        title=_fill(recipe.title_template, values),
        goal=_fill(recipe.goal_template, values),
        done_criteria=_fill(recipe.done_criteria, values),
        prompt=_fill(recipe.charter_template, values),
        suspend_on=recipe.suspend_on,
        resolution=resolution,
        requires=recipe.requires,
        labels=labels,
        require_verification=recipe.require_verification,
        params={k: values[k] for k in values},
    )


def exclusive_key_for(rendered: RenderedRecipe) -> str | None:
    if rendered.recipe == worktree_audit.NAME:
        return f"{worktree_audit.NAME}:{rendered.params['scope']}"
    return None


def verification_options(rendered: RenderedRecipe) -> dict[str, bool]:
    if rendered.require_verification is None:
        return {}
    return {"require_verification": rendered.require_verification}


def dedup_key_for(rendered: RenderedRecipe) -> str:
    """Return the stable live-work identity for a rendered recipe.

    Reviewer identity is keyed only to the target change. Guidance, base-branch
    wording, landing model, and other config may evolve without forking a live
    review. The queue permits the same key again only after the prior generation
    becomes terminal.
    """
    if rendered.recipe == worktree_audit.NAME:
        return f"recipe:{worktree_audit.NAME}:{worktree_audit.identity(rendered.params)}"
    if rendered.recipe == "reviewer":
        return (
            "recipe:reviewer:target="
            + canonical_reviewer_target(
                rendered.params["repo"], rendered.params["pr"]
            )
        )
    parts = ":".join(f"{k}={rendered.params[k]}" for k in sorted(rendered.params))
    return f"recipe:{rendered.recipe}:{parts}"
