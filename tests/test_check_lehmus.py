import importlib.util
from pathlib import Path

import pytest

_path = Path(__file__).parent.parent / "scripts" / "check_lehmus.py"
_spec = importlib.util.spec_from_file_location("check_lehmus", _path)
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


@pytest.mark.parametrize("rationale", [
    "Walking to the tree so I can gather wood for tools.",
    "Need to reach x=10 z=-4.",
])
def test_sensible_rationale_passes(rationale):
    assert check.sensible_rationale(rationale)


@pytest.mark.parametrize("rationale", [
    None, 42, "", "   ", "go", "move there",
    "x" * 201,
    "first line\nsecond line",
])
def test_bad_rationale_fails(rationale):
    assert not check.sensible_rationale(rationale)


@pytest.mark.parametrize("reply", [
    "The bot is at x = -39.5, y = 68, z = 5.5.",
    "Position: (-40, 68, 5)",
])
def test_mentions_position_passes(reply):
    assert check.mentions_position(reply, {"x": -39.5, "y": 68, "z": 5.5})


@pytest.mark.parametrize("reply", ["The bot is at x = -39.5.", "I don't know.", "x=12, z=7"])
def test_mentions_position_fails(reply):
    assert not check.mentions_position(reply, {"x": -39.5, "y": 68, "z": 5.5})
