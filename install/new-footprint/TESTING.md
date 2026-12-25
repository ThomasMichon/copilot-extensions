# Testing the new-footprint bootstrap

`.github/workflows/new-footprint-bootstrap-acceptance.yml` is the cold,
first-touch lane for the opt-in `install/new-footprint` bootstrap. It is not a
required check. It runs on demand and for relevant PR paths on Linux and
Windows.

## Script contracts

The script-contract jobs run every `install/new-footprint/test_*.py` case:
selector policy, handoff failure and onboarding contracts under bash,
PowerShell 7 and Windows PowerShell. Run them locally through the repository's
seasoned Python wrapper (Windows shells resolve `tools/run-python.cmd`):

```text
tools/run-python --with pytest --with "pyyaml>=6.0.3" --with "packaging>=25" -m pytest install/new-footprint -p no:cacheprovider -rs
```

## Cold bootstrap

Each cold-bootstrap job starts from a fresh hosted runner, an empty
`HOME`/`USERPROFILE`, no setup-python and no uv cache. It:

1. proves a profile without the opt-in is refused before any profile or root
   write;
2. runs `bootstrap.sh --force-new-footprint` or
   `bootstrap.ps1 -ForceNewFootprint` into a runner-temporary root;
3. checks the selector is exactly `new` plus a newline, and that exactly one
   Manager version imports and runs its footprint entry;
4. reruns without the opt-in flag and requires the same installed versions and
   an unchanged selector. Each run reports the published `main` commit it
   selected. If a promotion moved `main` between runs, the rerun legitimately
   installs the newer release, so the lane converges again against that result
   (at most three runs) instead of failing on unrelated publication activity.

The bootstrap entry and driver come from the exact checked-out source, but
bootstrap has no local-release source: the Manager it installs is the published
release the selected repository's `main` resolves to. The lane therefore
qualifies the checked-out bootstrap code against the current published release,
not an unpublished candidate Manager. It never targets an operator profile,
handoff repository or real machine.

Do not run `--force-new-footprint` outside a disposable profile: it writes the
real profile selector.
