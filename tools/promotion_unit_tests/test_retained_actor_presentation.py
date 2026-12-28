"""The Windows presentation extension cannot enlarge the private loader boundary."""

import ast
from pathlib import Path

import pytest

from promotion_unit_contract import UnitEvidenceError
from release_helper_loaders import _ACTOR_SOURCE, dynamic_loads


_WARNING = '"WARNING: installer output forwarding was incomplete.\\n"'


def _actor_source() -> str:
    return (Path(__file__).resolve().parents[2] / _ACTOR_SOURCE).read_text(encoding="utf-8")


def test_retained_presentation_notice_is_bounded_data_not_a_source_pin() -> None:
    source = _actor_source()
    assert _WARNING in source
    tree = ast.parse(source.replace(_WARNING, '"WARNING: optional installer output was lost.\\n"', 1))
    before = ast.dump(tree)
    assert dynamic_loads(tree, _ACTOR_SOURCE) == set()
    assert ast.dump(tree) == before


@pytest.mark.parametrize(("before", "after"), [
    (_WARNING, "get_notice()"),
    (_WARNING, repr("WARNING: " + "x" * 150 + "\n")),
    ("WindowsOutputActivity(handle)", "WindowsOutputActivity(args.owner_handle)"),
    ('["--activity-handle", str(activity.handle)]', '["--activity-handle", str(handle)]'),
    ("activity_observer=activity.observe if activity is not None else None", "activity_observer=lambda: True"),
    ("                    activity.notify()\n                    reported = progress",
     "                    reported = progress\n                    activity.notify()"),
    ("    activity = None\n    process = None", "    process = None\n    activity = None"),
    ('diagnostics = _load_resource("installer_guardian_diagnostics", path)',
     'diagnostics = _load_resource("installer_guardian_diagnostics", path.with_name("other.py"))'),
])
def test_retained_presentation_projection_refuses_unqualified_effects(before: str, after: str) -> None:
    source = _actor_source()
    assert before in source
    with pytest.raises(UnitEvidenceError, match="retained runtime actor source shape changed"):
        dynamic_loads(ast.parse(source.replace(before, after, 1)), _ACTOR_SOURCE)
