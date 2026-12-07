"""Claude Code PreToolUse hook: refuse `git push` that would update `main` directly.

Changes reach `main` through pull requests (see the Git workflow in CLAUDE.md).
Exit code 2 blocks the tool call and shows stderr to the agent.
"""
import json
import re
import shlex
import subprocess
import sys

PROTECTED = {"main", "refs/heads/main"}
# Flags whose next token is a value, not a refspec.
VALUE_FLAGS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def current_branch(cwd):
    r = subprocess.run(["git", "-C", cwd, "branch", "--show-current"], capture_output=True, text=True)
    return r.stdout.strip()


def pushes_to_main(command, branch_of):
    """True if any `git push` in a shell command would update main.

    branch_of(path) returns the checked-out branch of the repo at path.
    shortcut: parses plain commands only (not eval, variables or aliases); GitHub branch protection is the real guarantee.
    """
    for segment in re.split(r"&&|\|\||[;|\n]", command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            continue
        if "git" not in tokens:
            continue
        tokens = tokens[tokens.index("git") + 1:]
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
        while args:
            arg = args.pop(0)
            if arg in ("--all", "--mirror", "--branches"):
                return True
            if arg in VALUE_FLAGS and args:
                args.pop(0)
            elif not arg.startswith("-"):
                positional.append(arg)
        refspecs = positional[1:]  # positional[0] is the remote
        if not refspecs:
            if branch_of(cwd) == "main":
                return True
            continue
        for spec in refspecs:
            dest = spec.lstrip("+").split(":")[-1]
            if dest in PROTECTED or (dest == "HEAD" and branch_of(cwd) == "main"):
                return True
    return False


def main():
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command", "")
    base = data.get("cwd", ".")
    if pushes_to_main(command, lambda path: current_branch(path if path.startswith("/") else f"{base}/{path}")):
        print(
            "Blocked: changes reach main through a pull request. Create a branch "
            "(git switch -c <issue-number>-<slug>), push that branch, and open a PR "
            "with the template filled in (Closes #N plus the tasks.md items it ticks).",
            file=sys.stderr,
        )
        sys.exit(2)


if __name__ == "__main__":
    main()
