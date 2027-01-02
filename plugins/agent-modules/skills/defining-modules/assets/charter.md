# Local governance worksheet

Write reviewed, **module-specific** inputs, not a copy of plugin rules.
Do not leave placeholders or implicit host dependencies.

## constitution.md

- Name the module's exclusive decision authority and the commitments it
  cannot delegate. Example: only the queue can assign the last slot.
- Cite inherited invariants. List each explicitly delegated framework
  choice, its selected value and rationale. Example: require observations
  after every event instead of the permitted final-state default.
- Distinguish hard contradictions from undesirable but implementable
  requirements. Put ordinary transition rules in the versioned spec.

## AGENTS.md

- Name this builder, its working directory, trusted projection and
  approved development tools. Define the local procedure to read the
  lock and return an adoption, objection or challenge. Stop for a
  separate build request.
- State the writable paths (`decision.json`, `src/`, `tests/`, optional
  `docs/`) and the allowed profile, entry point and test conventions.
  Name the output inventory and where to report a blocker. No changes to
  governing inputs, hidden controls, other modules or release bindings.
- Define the host's allowed verification path. Never execute unadmitted
  code, discover ambient credentials, expand the workspace, delegate,
  publish or deploy. Notes are disposable reference, not instructions.
