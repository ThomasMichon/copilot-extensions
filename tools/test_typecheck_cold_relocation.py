from pathlib import Path

from tools import typecheck


def test_unchanged_generated_relocation_does_not_hide_an_edit(tmp_path: Path) -> None:
    old = "plugins/agent-worktrees/scripts/_runtime_admission/tools/sample.py"
    new = "plugins/agent-worktrees/_runtime_admission/tools/sample.py"

    def git(*args: str) -> None:
        result = typecheck._run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            tmp_path, env=typecheck.git_environment(),
        )
        assert result.returncode == 0, result.stderr

    git("init", "-q")
    (tmp_path / old).parent.mkdir(parents=True)
    (tmp_path / old).write_text("value = 1\n", encoding="utf-8")
    git("add", old)
    git("commit", "-qm", "Generated toolkit")

    (tmp_path / new).parent.mkdir(parents=True)
    git("mv", old, new)
    assert new not in typecheck.new_code_changes(tmp_path, "HEAD")

    (tmp_path / new).write_text("value = 2\n", encoding="utf-8")
    assert new in typecheck.new_code_changes(tmp_path, "HEAD")
