"""Unit tests for tools/check-workflow-hygiene.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "check_workflow_hygiene", ROOT / "tools" / "check-workflow-hygiene.py"
)
assert SPEC is not None and SPEC.loader is not None
MODULE: Any = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_pr_workflow_requires_concurrency_with_cancellation(tmp_path: Path) -> None:
    missing = _write(
        tmp_path,
        "sample.yml",
        """
name: Sample
on:
  pull_request:
    branches: [dev]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    errors = MODULE.check_workflow(missing)
    assert any("concurrency" in err for err in errors)

    no_cancel = _write(
        tmp_path,
        "no-cancel.yml",
        """
name: No cancel
on:
  pull_request:
    branches: [dev]
concurrency:
  group: sample-${{ github.ref }}
  cancel-in-progress: false
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    assert any("concurrency" in err for err in MODULE.check_workflow(no_cancel))

    good = _write(
        tmp_path,
        "good.yml",
        """
name: Good
on:
  pull_request:
    branches: [dev]
concurrency:
  group: sample-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(good) == []


def test_pr_push_workflow_requires_concurrency(tmp_path: Path) -> None:
    bad = _write(
        tmp_path,
        "push-pr.yml",
        """
name: Push PR
on:
  push:
    branches: ["pr/**"]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    assert any("concurrency" in err for err in MODULE.check_workflow(bad))


def test_unscoped_pr_job_and_macos_caps(tmp_path: Path) -> None:
    macos_jobs = "\n".join(
        f"  mac-{i}:\n    runs-on: macos-latest\n    steps:\n      - run: echo {i}"
        for i in range(5)
    )
    too_many_mac = _write(
        tmp_path,
        "mac-heavy.yml",
        f"""
name: Mac heavy
on:
  pull_request:
    branches: [dev]
concurrency:
  group: mac-${{{{ github.ref }}}}
  cancel-in-progress: true
jobs:
{macos_jobs}
""",
    )
    errors = MODULE.check_workflow(too_many_mac)
    assert any("macOS" in err for err in errors)

    gated_jobs = "\n".join(
        f"  mac-{i}:\n    needs: changes\n    if: needs.changes.outputs.run == 'true'\n"
        f"    runs-on: macos-latest\n    steps:\n      - run: echo {i}"
        for i in range(5)
    )
    gated = _write(
        tmp_path,
        "mac-gated.yml",
        f"""
name: Mac gated
on:
  pull_request:
    branches: [dev]
concurrency:
  group: mac-${{{{ github.ref }}}}
  cancel-in-progress: true
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
{gated_jobs}
""",
    )
    assert MODULE.check_workflow(gated) == []


@pytest.mark.parametrize(
    ("cron", "rejected"),
    [
        ("17 * * * *", True),
        ("0 */2 * * *", True),
        ("0 0,4,8,12,16,20 * * *", True),
        ("17 */6 * * *", False),
        ("30 9 * * 1", False),
        ("23 10 * * *", False),
    ],
)
def test_schedule_frequency_guard(tmp_path: Path, cron: str, rejected: bool) -> None:
    wf = _write(
        tmp_path,
        "sched.yml",
        f"""
name: Scheduled
on:
  schedule:
    - cron: "{cron}"
jobs:
  sweep:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    errors = MODULE.check_workflow(wf)
    assert bool(errors) is rejected
