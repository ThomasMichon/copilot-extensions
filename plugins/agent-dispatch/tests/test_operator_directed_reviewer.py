"""Operator-directed replacement stays within the reviewer's landing model."""

from agent_dispatch import recipes


def test_rendered_reviewer_retains_directed_exception_and_source_custody() -> None:
    rendered = recipes.render_recipe("reviewer", {"repo": "example/project", "pr": "42"})
    assert rendered.params["land"] == "self"
    assert "direct operator instruction naming the source PR" in rendered.prompt
    assert "original contributor's attribution" in rendered.prompt
    assert "keep it open until the replacement" in rendered.prompt
    assert "does not bypass repository permissions, review, checks, or merge gates" in rendered.prompt

    feedback = recipes.render_recipe(
        "reviewer", {"repo": "example/project", "pr": "42", "land": "author"},
    )
    assert "land=author remains feedback-only" in feedback.prompt
    assert "Never merge on the author's behalf" in feedback.prompt
