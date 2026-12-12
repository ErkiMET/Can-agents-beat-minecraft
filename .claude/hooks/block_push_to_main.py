"""Claude Code PreToolUse hook: refuse `git push` to `main` or non-issue branches.

Changes reach `main` through pull requests from `<issue-number>-<slug>` branches
(see the Git workflow in CLAUDE.md). Exit code 2 blocks the tool call and shows
stderr to the agent.
"""
import json
import re
import shlex
import subprocess
import sys

PROTECTED = {"main", "refs/heads/main"}
ISSUE_BRANCH_RE = re.compile(r"^\d+-[a-z0-9-]+$")
# Flags whose next token is a value, not a refspec.
VALUE_FLAGS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}

_MAIN_BLOCK_MSG = (
    "Blocked: changes reach main through a pull request. Create a branch "
    "(git switch -c <issue-number>-<slug>), push that branch, and open a draft PR "
    "(gh pr create --draft) with the template filled in (Closes #N plus the tasks.md items it ticks)."
)


def _branch_block_msg(branch: str) -> str:
    return (
        f"Blocked: branch {branch!r} does not match <issue-number>-<slug>. "
        "Create an issue branch (git switch -c <issue-number>-<slug>), push it, "
        "and open a draft PR (gh pr create --draft)."
    )


def current_branch(cwd):
    r = subprocess.run(["git", "-C", cwd, "branch", "--show-current"], check=False, capture_output=True, text=True)
    return r.stdout.strip()


def push_block_reason(command, branch_of) -> str | None:
    """Return a block message if any `git push` targets main or a non-issue branch.

    branch_of(path) returns the checked-out branch of the repo at path.
    shortcut: parses plain commands only (not eval, variables or aliases); GitHub branch protection is the real guarantee.
    """
    for segment in re.split(r"&&|\|\||[;|\n]", command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        if not tokens or tokens[0] != "git":
            continue
        tokens = tokens[1:]
        cwd = "."
        while tokens and tokens[0].startswith("-"):  # git global options, e.g. -C <path>
            opt = tokens.pop(0)
            if opt in ("-C", "-c") and tokens:
                value = tokens.pop(0)
                if opt == "-C":
                    cwd = value
        if not tokens or tokens[0] != "push":
            continue
        args, positional = tokens[1:], []
        is_delete = False
        while args:
            arg = args.pop(0)
            if arg in ("--all", "--mirror", "--branches"):
                return _MAIN_BLOCK_MSG
            if arg in ("--delete", "-d"):
                is_delete = True
            elif arg in VALUE_FLAGS and args:
                args.pop(0)
            elif not arg.startswith("-"):
                positional.append(arg)
        refspecs = positional[1:]  # positional[0] is the remote
        if not refspecs:
            branch = branch_of(cwd)
            if branch == "main":
                return _MAIN_BLOCK_MSG
            if not ISSUE_BRANCH_RE.match(branch):
                return _branch_block_msg(branch)
            continue
        for spec in refspecs:
            is_empty_delete = False
            if ":" in spec:
                src, dest = spec.lstrip("+").split(":", 1)
                is_empty_delete = src == ""
            else:
                dest = spec.lstrip("+")
            dest_name = dest.removeprefix("refs/heads/")
            if dest in PROTECTED or dest_name == "main" or (dest == "HEAD" and branch_of(cwd) == "main"):
                return _MAIN_BLOCK_MSG
            if is_delete or is_empty_delete:
                continue
            target = branch_of(cwd) if dest == "HEAD" else dest_name
            if not ISSUE_BRANCH_RE.match(target):
                return _branch_block_msg(target)
    return None


def pushes_to_main(command, branch_of):
    """True if any `git push` in a shell command would update main."""
    return push_block_reason(command, branch_of) == _MAIN_BLOCK_MSG


def main():
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command", "")
    base = data.get("cwd", ".")
    reason = push_block_reason(command, lambda path: current_branch(path if path.startswith("/") else f"{base}/{path}"))
    if reason is not None:
        print(reason, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
