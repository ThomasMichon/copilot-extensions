---
name: setting-up-modules
description: Set up repo module agents and modules_root. Not imports.
---

# Set up module development

Start with the intended checkout, the requested change and the
[repository convention](references/repository.md). Discovery is read-only:
do not run candidate code, provision a host or infer opt-in from a folder.

1. Resolve the checkout and read `.copilot-extensions/modules/config.yaml`.
   Report `not_adopted`, `invalid`, `root_missing`, empty or populated.
   Inventory immediate children and return every invalid entry in path
   order. Do not silently switch roots. An incomplete inventory is not
   permission to build.
2. Identify the owners of public specifications, review policy, private
   controls, language profiles, isolated workspaces, session transport,
   tests and downstream packaging. Distinguish declared from available.
   Missing infrastructure need not block design.
3. For a proposal, return a minimal diff plan. For authorized setup, use
   the normal repository contribution path. Start from
   [config.yaml](assets/config.yaml); preserve a valid existing choice.
   Create the selected root with a short repository-specific index if
   empty. Keep public obligations and independent controls outside it.
   Do not migrate a legacy tree, change reviewer settings or copy plugin
   instructions into the checkout as a side effect.
4. For a custom root, compare selection with trusted reviewer policy.
   Report any gap before placing code there. A proposal cannot exempt
   itself. Recheck discovery from the checkout root and a nested path.

Return the config path, resolved relative root, IDs, errors, changes,
missing capabilities and next action. Name the first decision boundary
for `defining-modules`. Do not claim execution readiness from valid YAML.

For a pre-existing experiment, map one concrete role to the convention.
Record deviations explicitly. A nested collection of unrelated layouts
is not a valid flat modules root. Do not relabel prior work as a new build.
