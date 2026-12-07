import importlib.util
from pathlib import Path

import pytest

_path = Path(__file__).parent.parent / ".claude" / "hooks" / "block_push_to_main.py"
_spec = importlib.util.spec_from_file_location("block_push_to_main", _path)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def on(branch):
    return lambda path: branch


@pytest.mark.parametrize("command", [
    "git push",
    "git push -u origin",
    "git push origin main",
    "git push origin HEAD:main",
    "git push --force origin +feature:main",
    "git push origin refs/heads/main",
    "git push --all origin",
    "cd x && git -C repo push",
    "git add . && git commit -m 'msg; still msg' && git push",
])
def test_blocks_pushes_that_update_main(command):
    assert hook.pushes_to_main(command, on("main"))


@pytest.mark.parametrize("command", [
    "git push",
    "git push -u origin 12-host-supervisor",
    "git push origin --delete 12-host-supervisor",
    "git push origin HEAD",
    "git status && git log",
    "gh pr merge 21 --merge --delete-branch",
    "echo git push origin main-notes",
])
def test_allows_branch_pushes(command):
    assert not hook.pushes_to_main(command, on("12-host-supervisor"))


def test_explicit_main_blocked_even_from_branch():
    assert hook.pushes_to_main("git push origin main", on("12-host-supervisor"))
