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
    paths: ["plugins/sample/**"]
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


def test_matrix_expansion_enforces_job_and_macos_caps(tmp_path: Path) -> None:
    single_matrix_mac = _write(
        tmp_path,
        "matrix-mac.yml",
        """
name: Matrix macOS
on:
  pull_request:
    branches: [dev]
concurrency:
  group: mac-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: macos-latest
    strategy:
      matrix:
        shard: [a, b, c, d, e, f]
    steps:
      - run: echo ok
""",
    )
    errors = MODULE.check_workflow(single_matrix_mac)
    assert any("macOS" in err for err in errors)

    dynamic_os_matrix = _write(
        tmp_path,
        "matrix-os.yml",
        """
name: Dynamic OS matrix
on:
  pull_request:
    branches: [dev]
concurrency:
  group: os-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [macos-latest, ubuntu-latest]
        shard: [1, 2, 3, 4, 5, 6, 7]
    steps:
      - run: echo ok
""",
    )
    errors = MODULE.check_workflow(dynamic_os_matrix)
    assert any("expanded PR jobs" in err for err in errors)
    assert any("macOS" in err for err in errors)

    include_exclude = _write(
        tmp_path,
        "matrix-inc-exc.yml",
        """
name: Include exclude
on:
  pull_request:
    branches: [dev]
    paths: ["plugins/sample/**"]
concurrency:
  group: ie-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [macos-latest]
        shard: [1, 2, 3, 4, 5]
        exclude:
          - os: macos-latest
            shard: 5
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(include_exclude) == []

    include_macos_over_linux = _write(
        tmp_path,
        "matrix-inc-mac.yml",
        """
name: Include macOS entries
on:
  pull_request:
    branches: [dev]
    paths: ["plugins/sample/**"]
concurrency:
  group: im-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest]
        include:
          - os: macos-latest
            slot: 1
          - os: macos-latest
            slot: 2
          - os: macos-latest
            slot: 3
          - os: macos-latest
            slot: 4
          - os: macos-latest
            slot: 5
    steps:
      - run: echo ok
""",
    )
    assert any("macOS" in err for err in MODULE.check_workflow(include_macos_over_linux))

    metadata_only_include = _write(
        tmp_path,
        "matrix-meta-inc.yml",
        """
name: Metadata only include
on:
  pull_request:
    branches: [dev]
    paths: ["plugins/sample/**"]
concurrency:
  group: mi-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]
        include:
          - extra_flag: enabled
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(metadata_only_include) == []

    gated = _write(
        tmp_path,
        "mac-gated.yml",
        """
name: Mac gated
on:
  pull_request:
    branches: [dev]
    paths: ["plugins/sample/**"]
concurrency:
  group: mac-${{ github.ref }}
  cancel-in-progress: true
jobs:
  changes:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
  test:
    needs: changes
    if: needs.changes.outputs.run == 'true'
    runs-on: macos-latest
    strategy:
      matrix:
        shard: [a, b, c, d, e]
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(gated) == []


@pytest.mark.parametrize(
    ("cron", "rejected"),
    [
        ("17 * * * *", True),
        ("0 */2 * * *", True),
        ("0 0-23 * * *", True),
        ("*/5 0 * * *", True),
        ("0,30 9 * * *", True),
        ("0 0,4,8,12,16,20 * * *", True),
        ("0 0,3,12,18 * * *", True),
        ("0 0,23 * * *", True),
        ("*/5 0 * * 1", True),
        ("17 * * * MON", True),
        ("0 0,23 * * MON", False),
        ("0 9 1 JAN *", False),
        ("0 0,23 * * 1", False),
        ("17 */6 * * *", False),
        ("0 0,6,12,18 * * *", False),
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


def test_pr_push_with_paths_and_fanout_and_dynamic_matrix_are_flagged(tmp_path: Path) -> None:
    push_paths = _write(
        tmp_path,
        "push-paths.yml",
        """
name: Push paths
on:
  push:
    branches: ["pr/**"]
    paths: ["plugins/a/**"]
concurrency:
  group: pp-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: windows-latest
    strategy:
      matrix:
        shard: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    steps:
      - run: echo ok
""",
    )
    errors = MODULE.check_workflow(push_paths)
    assert any("path-filtered push on pr/**" in err for err in errors)
    assert any("expanded PR jobs" in err for err in errors)

    ungated_dynamic = _write(
        tmp_path,
        "dynamic-ungated.yml",
        """
name: Dynamic ungated
on:
  pull_request:
    branches: [dev]
concurrency:
  group: dyn-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
  run:
    needs: plan
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: ${{ fromJson(needs.plan.outputs.shards) }}
    steps:
      - run: echo ok
""",
    )
    assert any("fromJson" in err for err in MODULE.check_workflow(ungated_dynamic))

    gated_dynamic = _write(
        tmp_path,
        "dynamic-gated.yml",
        """
name: Dynamic gated
on:
  pull_request:
    branches: [dev]
    paths: ["plugins/sample/**"]
concurrency:
  group: dyn-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
  run:
    needs: plan
    if: needs.plan.outputs.shards != '[]'
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: ${{ fromJson(needs.plan.outputs.shards) }}
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(gated_dynamic) == []


def test_broad_pr_paths_uv_cache_and_pr_timeout_are_enforced(tmp_path: Path) -> None:
    unfiltered = _write(
        tmp_path,
        "unfiltered-pr.yml",
        """
name: Unfiltered
on:
  pull_request:
    branches: [dev]
concurrency:
  group: u-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 240
    steps:
      - uses: astral-sh/setup-uv@v9.0.0
        with:
          version: "0.13.7"
""",
    )
    errors = MODULE.check_workflow(unfiltered)
    assert any("narrow paths:" in err for err in errors)
    assert any("enable-cache" in err for err in errors)
    assert any("timeout-minutes: 240" in err for err in errors)

    catch_all = _write(
        tmp_path,
        "catch-all.yml",
        """
name: Catch all
on:
  pull_request:
    branches: [dev]
    paths:
      - plugins/**
      - libs/**
concurrency:
  group: c-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: ${{ github.event_name == 'pull_request' && 45 || 240 }}
    steps:
      - uses: astral-sh/setup-uv@v9.0.0
        with:
          version: "0.13.7"
          enable-cache: false
""",
    )
    errors2 = MODULE.check_workflow(catch_all)
    assert any("catch-all glob" in err for err in errors2)
    assert not any("enable-cache" in err for err in errors2)
    assert not any("timeout-minutes" in err for err in errors2)

    recursive_catch_alls = _write(
        tmp_path,
        "recursive-catch-all.yml",
        """
name: Recursive catch all
on:
  pull_request:
    branches: [dev]
    paths:
      - "**/*"
      - "plugins/**/*"
      - "libs/*/**"
      - "./services/**"
concurrency:
  group: r-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    errors3 = MODULE.check_workflow(recursive_catch_alls)
    assert any(
        "**/*" in err and "plugins/**/*" in err and "libs/*/**" in err and "./services/**" in err
        for err in errors3
    )

    scoped_ok = _write(
        tmp_path,
        "scoped-ok.yml",
        """
name: Scoped ok
on:
  pull_request:
    branches: [dev]
    paths:
      - "plugins/agent-vault/**"
      - "plugins/*/hooks.json"
      - "services/chat/**"
      - "!**/*.md"
concurrency:
  group: s-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
""",
    )
    assert MODULE.check_workflow(scoped_ok) == []


def test_validate_directory_skips_lock_yaml_files(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "compiled.lock.yaml",
        """
name: Compiled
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
    assert MODULE.validate_directory(tmp_path) == []
